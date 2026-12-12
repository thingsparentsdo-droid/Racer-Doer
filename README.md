# Racer Doer

Racer Doer is a local terminal AI assistant powered by Ollama. It rewrites
prompts, asks for missing choices, uses local tools, keeps chat history, and
supports Windows speech input and output.

## Easy install

The latest release installer installs Python dependencies, Ollama, the required
Gemma models, and the `racer` terminal launcher.

### Windows

Open PowerShell and run:

```powershell
$exe = Join-Path $env:TEMP "racer-installer.exe"
Invoke-WebRequest "https://github.com/thingsparentsdo-droid/racer-doer/releases/latest/download/racer-installer.exe" -OutFile $exe
& $exe
```

### Linux

Open a terminal and run:

```bash
curl -fsSL https://github.com/thingsparentsdo-droid/racer-doer/releases/latest/download/install-linux.sh | bash
```

### macOS

Open Terminal and run:

```bash
curl -fsSL https://github.com/thingsparentsdo-droid/racer-doer/releases/latest/download/install-macos.sh | bash
```

The installer asks for confirmation before changing your system. It installs
the app under your user account and does not require administrator access for
the app or its Python environment.

## Start Racer Doer

Open a new terminal after installation, then run:

```bash
racer
```

Useful commands inside Racer Doer:

- `/help` - show available commands
- `/new` - start a new chat
- `/chats` - list saved chats
- `/switch <id>` - switch to a saved chat
- `/voice on` - enable Windows speech mode
- `/voice off` - return to text mode

Press `Ctrl+C` to exit.

## What the installer installs

- Racer Doer in a per-user application directory
- A private Python virtual environment
- `ollama`, `requests`, and `rich`
- Ollama itself when it is not already installed
- `gemma4:e2b`, `gemma4:e4b`, and `gemma4:12b`
- A `racer` command on your terminal `PATH`

The three local models use roughly 20 GB of disk space. The installer may take
several minutes while downloading them.

## Advanced installer options

Run the Windows executable or the Linux/macOS script with:

```text
--yes             Skip the confirmation prompt
--app-dir PATH    Install to a custom directory
--skip-ollama     Do not install Ollama
--skip-models     Do not download the three Gemma models
--skip-launcher   Do not create the racer terminal launcher
```

Example:

```bash
bash install-linux.sh --yes --app-dir "$HOME/racer-doer"
```

## Development

Run the smoke and compile suite with:

```bash
python -m unittest discover -s . -p "test_*.py" -v
```

The suite compiles every repository Python file and checks the prompt-choice,
essay fallback, numbered menu, Custom, You decide, and installer behavior.