# PyShell OS

Run the shell with:

```bash
python3 pysh.py
```

The shell saves its file system to `disk.img`. It keeps command history, aliases, and scheduler job output in the toy file system. The file system uses a bytearray disk with inodes, bitmaps, directories, direct blocks, and an indirect block.

Useful commands include `submit COMMAND [PRIORITY]`, `policy fcfs`, `policy priority`, `schedule`, `memstat`, `pipe command | command`, `jobs`, `fg`, `bg`, `kill`, `history`, `alias name=command`, and the file-system commands `mkdir`, `ls`, `write`, `cat`, `rm`, `stat`, `fsstat`, and `save`.
