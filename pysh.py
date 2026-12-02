import argparse
import os
import shlex
import signal
import subprocess
import sys
import threading
import time

from toyfs import FSError, ToyFS


class MemoryPool:
    def __init__(self, size=10000):
        self.blocks = [(0, size, None)]

    def alloc(self, name, size):
        for index, (start, amount, owner) in enumerate(self.blocks):
            if owner is None and amount >= size:
                self.blocks[index] = (start, size, name)
                if amount > size:
                    self.blocks.insert(index + 1, (start + size, amount - size, None))
                return start
        return None

    def free(self, name):
        for index, block in enumerate(self.blocks):
            if block[2] == name:
                self.blocks[index] = (block[0], block[1], None)
                self.join_holes()
                return

    def join_holes(self):
        result = []
        for block in self.blocks:
            if result and result[-1][2] is None and block[2] is None:
                old = result[-1]
                result[-1] = (old[0], old[1] + block[1], None)
            else:
                result.append(block)
        self.blocks = result

    def stats(self):
        used = sum(block[1] for block in self.blocks if block[2] is not None)
        free_blocks = [block[1] for block in self.blocks if block[2] is None]
        free = sum(free_blocks)
        largest = max(free_blocks, default=0)
        return used, free, largest


class JobRunner:
    def __init__(self, store):
        self.store = store
        self.pending = []
        self.records = {}
        self.next_number = 1
        self.policy = "fcfs"
        self.lock = threading.Lock()
        self.ready = threading.Condition(self.lock)
        self.stopping = False
        self.worker = threading.Thread(target=self.work)
        self.worker.start()

    def add(self, command, priority=0):
        with self.ready:
            number = self.next_number
            self.next_number += 1
            self.records[number] = {
                "command": command,
                "priority": priority,
                "state": "waiting",
                "submitted": time.monotonic(),
            }
            self.pending.append(number)
            self.ready.notify()
        return number

    def choose(self):
        if self.policy == "priority":
            return min(self.pending, key=lambda number: (self.records[number]["priority"], number))
        return self.pending[0]

    def work(self):
        while True:
            with self.ready:
                while not self.pending and not self.stopping:
                    self.ready.wait()
                if self.stopping and not self.pending:
                    return
                number = self.choose()
                self.pending.remove(number)
                record = self.records[number]
                record["state"] = "running"
                record["started"] = time.monotonic()

            result = subprocess.run(
                shlex.split(record["command"]), capture_output=True, text=True
            )
            output = result.stdout + result.stderr
            if not output:
                output = "(no output)\n"
            spot = self.store.pool.alloc(f"job{number}", max(len(output), 1))
            if spot is None:
                output = output[:10000] + "\n(output was shortened)\n"
                spot = self.store.pool.alloc(f"job{number}", len(output))
            with self.store.lock:
                self.store.fs.write(f"/logs/job{number}", output)
            self.store.pool.free(f"job{number}")

            with self.ready:
                record["state"] = "done"
                record["returncode"] = result.returncode
                record["finished"] = time.monotonic()

    def show(self):
        with self.lock:
            for number in sorted(self.records):
                record = self.records[number]
                if "started" in record:
                    waiting = record["started"] - record["submitted"]
                else:
                    waiting = 0
                if "finished" in record:
                    turnaround = record["finished"] - record["submitted"]
                else:
                    turnaround = 0
                print(
                    f"[{number}] {record['state']} priority {record['priority']} "
                    f"wait {waiting:.2f}s turnaround {turnaround:.2f}s "
                    f"{record['command']}"
                )

    def stop(self):
        with self.ready:
            self.stopping = True
            self.ready.notify()
        self.worker.join()


class Shell:
    def __init__(self, image):
        self.image = image
        self.fs = ToyFS(image)
        self.lock = threading.Lock()
        self.pool = MemoryPool()
        self.background = {}
        self.next_background = 1
        self.aliases = {}
        self.make_directories()
        self.read_aliases()
        self.runner = JobRunner(self)

    def make_directories(self):
        for path in ("/logs", "/etc"):
            try:
                with self.lock:
                    self.fs.mkdir(path)
            except FSError:
                pass

    def read_aliases(self):
        try:
            with self.lock:
                text = self.fs.read("/etc/aliases")
            for line in text.splitlines():
                if "=" in line:
                    name, command = line.split("=", 1)
                    self.aliases[name] = command
        except FSError:
            pass

    def save_aliases(self):
        text = "".join(f"{name}={command}\n" for name, command in self.aliases.items())
        with self.lock:
            self.fs.write("/etc/aliases", text)

    def poll_background(self):
        for number, process in list(self.background.items()):
            result = process.poll()
            if result is not None:
                print(f"[{number}] done ({result})")
                del self.background[number]

    def start_background(self, args):
        process = subprocess.Popen(args)
        number = self.next_background
        self.next_background += 1
        self.background[number] = process
        print(f"[{number}] {process.pid}")

    def run(self):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        while True:
            self.poll_background()
            try:
                line = input("pysh> ").strip()
            except EOFError:
                print()
                break
            if not line:
                continue
            with self.lock:
                try:
                    old_history = self.fs.read("/history")
                except FSError:
                    old_history = ""
                self.fs.write("/history", old_history + line + "\n")
            if self.command(line) is False:
                break
        self.close()

    def command(self, line):
        try:
            args = shlex.split(line)
        except ValueError as error:
            print(f"error: {error}")
            return True
        if not args:
            return True
        if args[0] in self.aliases:
            args = shlex.split(self.aliases[args[0]]) + args[1:]
        command = args[0]

        try:
            if command == "exit" or command == "quit":
                return False
            if command == "cd":
                os.chdir(args[1] if len(args) > 1 else os.path.expanduser("~"))
            elif command == "jobs":
                self.poll_background()
                for number, process in self.background.items():
                    print(f"[{number}] running {process.pid}")
            elif command == "fg" and len(args) == 2:
                number = int(args[1].lstrip("%"))
                process = self.background.pop(number)
                process.wait()
            elif command == "bg" and len(args) == 2:
                number = int(args[1].lstrip("%"))
                if number in self.background:
                    print(f"[{number}] running")
            elif command == "kill" and len(args) == 2:
                number = int(args[1].lstrip("%"))
                process = self.background.pop(number)
                process.terminate()
                process.wait()
                print(f"[{number}] terminated")
            elif command == "submit":
                priority = 0
                if len(args) > 2 and args[-1].isdigit():
                    priority = int(args.pop())
                number = self.runner.add(shlex.join(args[1:]), priority)
                print(f"submitted job {number}")
            elif command == "policy":
                if len(args) != 2 or args[1] not in ("fcfs", "priority"):
                    print("usage: policy fcfs|priority")
                else:
                    self.runner.policy = args[1]
                    print(f"policy: {args[1]}")
            elif command == "schedule":
                self.runner.show()
            elif command == "memstat":
                self.memory_status()
            elif command == "fsstat":
                with self.lock:
                    values = self.fs.fsstat()
                print(values)
            elif command == "history":
                with self.lock:
                    print(self.fs.read("/history"), end="")
            elif command == "alias":
                self.set_alias(args[1:])
            elif command == "ls":
                path = args[1] if len(args) > 1 else "/"
                with self.lock:
                    for name, size in self.fs.ls(path):
                        print(f"{name} {size}")
            elif command == "cat":
                with self.lock:
                    print(self.fs.read(args[1]), end="")
                    print()
            elif command == "mkdir":
                with self.lock:
                    self.fs.mkdir(args[1])
            elif command == "write":
                with self.lock:
                    self.fs.write(args[1], args[2])
            elif command == "rm":
                with self.lock:
                    self.fs.rm(args[1])
            elif command == "stat":
                with self.lock:
                    print(self.fs.stat(args[1]))
            elif command == "save":
                with self.lock:
                    self.fs.save(self.image)
            elif command == "pipe":
                self.run_pipe(line[4:].strip())
            else:
                background = args[-1] == "&"
                if background:
                    args.pop()
                if background:
                    self.start_background(args)
                else:
                    subprocess.run(args)
        except (FSError, OSError, IndexError, KeyError, ValueError) as error:
            print(f"error: {error}")
        return True

    def run_pipe(self, text):
        commands = [part.strip() for part in text.split("|")]
        if len(commands) < 2:
            print("usage: pipe command | command")
            return
        previous = None
        processes = []
        for index, command in enumerate(commands):
            args = shlex.split(command)
            last = index == len(commands) - 1
            process = subprocess.Popen(
                args,
                stdin=previous.stdout if previous else None,
                stdout=None if last else subprocess.PIPE,
            )
            if previous:
                previous.stdout.close()
            previous = process
            processes.append(process)
        for process in processes:
            process.wait()

    def set_alias(self, args):
        if not args:
            for name, command in self.aliases.items():
                print(f"alias {name}={command}")
            return
        text = " ".join(args)
        if "=" not in text:
            print("usage: alias name=command")
            return
        name, command = text.split("=", 1)
        self.aliases[name] = command
        self.save_aliases()

    def memory_status(self):
        values = {}
        try:
            with open("/proc/self/status") as status:
                for line in status:
                    if line.startswith("VmRSS") or line.startswith("VmSize"):
                        values[line.split(":")[0]] = line.split()[1]
        except OSError:
            values["VmRSS"] = "unknown"
        used, free, largest = self.pool.stats()
        print(f"{values.get('VmRSS', 'unknown')} kB RSS, {values.get('VmSize', 'unknown')} kB VSZ")
        print(f"toy pool used {used}, free {free}, largest hole {largest}")

    def close(self):
        self.runner.stop()
        with self.lock:
            self.fs.save(self.image)
        for process in self.background.values():
            process.terminate()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", default="disk.img")
    args = parser.parse_args()
    Shell(args.image).run()


if __name__ == "__main__":
    main()
