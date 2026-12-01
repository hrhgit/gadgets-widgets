# Gadgets Widgets

Custom desktop widgets for [Gadgets](https://github.com/hrhgit/gadgets).

## Widgets

- `agents`: Floating multi-agent status monitor for Claude Code, Codex, Antigravity (AGY), and DSH.

## Use with Gadgets

1. Open **Gadgets** menu bar → **组件目录 → 选择其他目录…**, and choose the root of this repository (the folder containing `widgets/`), or set:

```bash
GADGETS_HOME=/path/to/gadgets-widgets /path/to/Gadgets/gadget start
```

2. Install passive lifecycle hooks for `agents` (optional, enables instant updates on hook events):

```bash
python3 widgets/agents/install_hooks.py
```

## Tests

```bash
python3 -m unittest discover -s tests
```
