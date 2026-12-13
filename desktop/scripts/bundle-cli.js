#!/usr/bin/env node
// Cross-platform equivalent of bundle-cli.sh, used for the Windows build (no POSIX sh there): bundle the CLI with
// PyInstaller (onedir) into desktop/runtime/freehand, then check that the bundle starts. Run on each target OS.
// Never copy a developer's home, settings or credentials into the bundle.
"use strict";
const { spawnSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const root = path.resolve(__dirname, "..", "..");
const windows = process.platform === "win32";

function run(command, args, options = {}) {
  console.log(`> ${command} ${args.join(" ")}`);
  const result = spawnSync(command, args, { cwd: root, stdio: "inherit", shell: false, ...options });
  if (result.error) throw result.error;
  if (result.status !== 0) process.exit(result.status ?? 1);
}

const collect = ["freehand", "anthropic", "prompt_toolkit", "rich", ...(windows ? ["winpty"] : [])];
run(windows ? "uv.exe" : "uv", [
  "run", "--with", "pyinstaller", ...(windows ? ["--with", "pillow"] : []), "pyinstaller", "--noconfirm", "--clean", "--onedir", "--name", "freehand",
  "--distpath", path.join("desktop", "runtime"), "--workpath", path.join("desktop", ".pyinstaller"),
  "--specpath", path.join("desktop", ".pyinstaller"),
  ...collect.flatMap((name) => ["--collect-all", name]),
  "--hidden-import", "freehand.terminal_child", "--hidden-import", "freehand.__main__",
  ...(windows ? ["--icon", path.join(root, "desktop", "build", "icon.png")] : []),
  path.join("desktop", "bundle_entry.py"),
]);

const exe = path.join(root, "desktop", "runtime", "freehand", windows ? "freehand.exe" : "freehand");
const home = fs.mkdtempSync(path.join(os.tmpdir(), "freehand-bundle-check-"));
run(exe, ["--version"], { env: { ...process.env, FREEHAND_HOME: home } });
fs.rmSync(home, { recursive: true, force: true });
