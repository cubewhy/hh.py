# hh.py (Human-Harness)

I hate automated harnesses, this project is used in my daily drive.

## Usage

```bash
# Print prompt contract
hh --help

# Copy prompt contract to clipboard
hh clip --help

# Execute commands from clipboard and copy combined output back
hh clip

# Pipe commands directly via stdin
hh < commands.txt

```

## Build & One-Click Install

Build a standalone executable `.pyz` archive and install it to `~/.local/bin/hh`:

```bash
python3 scripts/build_pyz.py --install --compat-symlinks

```

`--compat-symlinks` also links `~/.local/bin/hh.py -> hh`.

## Compatibility

The program currently supports only GNU/Linux.

There are no plans to support other platforms.
