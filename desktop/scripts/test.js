"use strict";

const { spawnSync } = require("node:child_process");
const path = require("node:path");

const suites = new Map([
  ["build-deps", ["desktop_build_dependencies.js"]],
  ["updates", ["desktop_updates.js", "desktop_release_updates.js"]],
]);
const root = path.resolve(__dirname, "../..");
const suite = process.argv[2];

function run(executable, args, env) {
  const windows = process.platform === "win32";
  const guard = path.join(root, "tools", "ci", "windows_headless.py");
  // * Resolve Python through the project toolchain, avoiding the interactive Windows Store alias.
  const command = windows
    ? ["run", "--no-sync", "--offline", "python", "-I", "-S", guard, "--", executable, ...args] : args;
  const child = spawnSync(windows ? "uv" : executable, command, {
    env, cwd: path.join(root, "desktop"), stdio: "inherit", windowsHide: true,
  });
  if (child.error) console.error(`Desktop test launcher failed (${child.error.code}).`);
  if (child.status !== 0) process.exit(child.status ?? 1);
}

if (suite === "smoke") {
  // * Standalone smoke owns a fresh service. Only the installed-app pytest supplies a shared test home.
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) =>
    !["FREEHAND_HOME", "FREEHAND_DESKTOP_SMOKE_HOME", "FREEHAND_DESKTOP_SMOKE"].includes(key.toUpperCase())));
  env.FREEHAND_DESKTOP_SMOKE = "1";
  run(require("electron"), [".", ...process.argv.slice(3)], env);
} else if (suites.has(suite)) {
  for (const file of suites.get(suite)) run(process.execPath, [path.join(root, "tests", file)], process.env);
} else {
  console.error("Usage: node scripts/test.js smoke|build-deps|updates");
  process.exitCode = 2;
}
