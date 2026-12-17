# Daily use and extending the setup

## Mental model

| Layer | Tool | Manages |
| ----- | ---- | ------- |
| Binaries & apps | **Homebrew** | CLIs, GUI apps, casks, fonts |
| Runtimes & npm CLIs | **mise** | Node, Go, Rust, Python, infrastructure tools |
| Config files | **Home Manager / Nix** | dotfiles, symlinks, `.zshrc`, git config |
| System defaults | **nix-darwin** | macOS settings, Homebrew orchestration |

Homebrew installs the apps and baseline CLIs. Mise installs toolchains. Home Manager installs
language servers and custom commands, and manages configuration files.

## Daily use

| Command                                    | Description                                                           |
| ------------------------------------------ | --------------------------------------------------------------------- |
| `dotfiles workstation apply`               | Apply everything: brew installs/upgrades + Home Manager config        |
| `dotfiles apply`                           | Apply Home Manager config only (no brew changes)                      |
| `dotfiles update [--darwin]`               | Update flake inputs, then apply; `--darwin` also runs darwin-rebuild  |
| `dotfiles cleanup` | Preview disk usage and idle caches |
| `direnv allow`                             | Activate a project-local Nix dev environment (`.envrc`)               |
| `codex` | Launch Codex CLI |
| `z <project>`                              | Open a project in Zed                                                 |

> **When to use which apply command:**
> - `dotfiles workstation apply` — canonical. Installs/upgrades brew packages AND applies config. Use this after adding a new brew package.
> - `dotfiles apply` — config files only. No brew interaction. Use this for quick config edits.

## Disk space

Run `dotfiles cleanup` for a read-only report, sorted by size. To try the command from a
checkout before applying Home Manager, use `bash apps/scripts/dotfiles.sh cleanup` with
Python 3.9 or newer. The installed command includes its own Python interpreter.

```sh
dotfiles cleanup                         # preview caches and large data directories
dotfiles cleanup --apply                 # delete only eligible caches
dotfiles cleanup --builds --days 30      # preview caches and older Cargo builds
dotfiles cleanup --builds --days 30 --apply
```

- The default minimum age is 14 days. A recent modification anywhere in a cache protects
  the whole directory. Close build tools first. The command checks your open files with
  `lsof` and rechecks candidates before removal. Deletion is permanent.
- Candidates include abandoned Codex plugin staging folders, sample model caches, Go build
  data, npm downloads, pnpm metadata and the Gradle build cache. Tools may download or
  rebuild these files next time.
- `--builds` includes Cargo `target` directories up to three project levels under
  `PROJECTS_DIR` (default `~/Code`). A Cargo manifest, cache signature, Git ignore rule
  and absence of tracked files are required. Keep unique files outside build directories.
- Project `.local` data, VM disks, application databases and legacy asdf installs are for
  review only. The command never runs Docker, uses admin privileges or prunes toolchains.
  Reported GB use allocated blocks. Shared APFS blocks can reduce the space recovered.

Use `PROJECTS_DIR="$HOME/Development" dotfiles cleanup` for a different project root.
Choose a regular directory inside your home, outside hidden folders and Library.
For a one-off Rust test run with less build data, use `CARGO_INCREMENTAL=0 cargo test`.
This trades slower repeated builds for less incremental state.

Run the cleanup tests on macOS with `python3 -B -m unittest discover -s tests -v`.
They use temporary home directories.

## Per-project environments

Add a `.envrc` to any project to pin its toolchain:

```sh
# .envrc — picks up a project flake.nix devShell automatically
use flake
```

Or write a `flake.nix` in the project root with a `devShell` output. `direnv` will activate it on `cd`.

## Adding packages

Edit `hosts/darwin.nix` and add the formula or cask to the `homebrew.brews` or `homebrew.casks` list. Then run:

```sh
dotfiles workstation apply
```

- Formulas (CLIs): `homebrew.brews = [ ... "my-tool" ... ]`
- GUI apps / casks: `homebrew.casks = [ ... "my-app" ... ]`
- New tap needed: add to `homebrew.taps = [ ... "vendor/tap" ... ]`

Search packages at [formulae.brew.sh](https://formulae.brew.sh).

## Adding language runtimes

Use `mise` — edit `apps/mise/config.toml` and run `mise install`. No rebuild needed.

## Adding config-only modules (Nix)

1. Create `apps/<name>/module.nix`
2. Add it to the `imports` list in `default.nix`
3. Reference identity via `config.my.user.*` — never hardcode strings
4. Apply: `dotfiles apply`

## Notes on specific packages

- **dioxus-cli (`dx`):** No brew formula yet. Install with `curl -fsSL https://dioxuslabs.com/install.sh | bash` or `cargo binstall dioxus-cli`.
- **Zed:** Downloaded from the upstream binary on each `dotfiles apply` if a newer version is available.
- **Language servers:** installed via Home Manager in `apps/language-servers/module.nix`.
  Zed also manages its own language integrations automatically.
- **Codex CLI:** installed through a Homebrew cask. ChatGPT uses its existing standalone
  installation and app updater.
- **Security review:** see [tool-security.md](tool-security.md) for scope, findings, and update steps.
