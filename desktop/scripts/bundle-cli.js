// Build on the target OS and check the bundled executable with an isolated home.
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { spawnSync } = require("node:child_process");

const root = path.resolve(__dirname, "..", "..");

function run(command, args, env = process.env) {
  const result = spawnSync(command, args, { cwd: root, stdio: "inherit", env, windowsHide: true });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(`${command} exited with ${result.status ?? result.signal}`);
}

run("uv", ["run", "--with", "pyinstaller", "pyinstaller", "--noconfirm", "--clean", "--onedir", "--name", "freehand",
  "--distpath", "desktop/runtime", "--workpath", "desktop/.pyinstaller", "--specpath", "desktop/.pyinstaller",
  "--collect-all", "freehand", "--collect-all", "prompt_toolkit", "--collect-all", "rich",
  "--hidden-import", "freehand.terminal_child", "--hidden-import", "freehand.__main__", "desktop/bundle_entry.py"]);

const home = fs.mkdtempSync(path.join(os.tmpdir(), "freehand-bundle-"));
try {
  const executable = process.platform === "win32" ? "freehand.exe" : "freehand";
  run(path.join(root, "desktop", "runtime", "freehand", executable), ["--version"], { ...process.env, FREEHAND_HOME: home });
} finally {
  fs.rmSync(home, { recursive: true, force: true });
}
