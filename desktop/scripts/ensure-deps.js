"use strict";

// * Verify build dependencies before packaging so an existing node_modules never hides a lockfile change.
const fs = require("node:fs");
const path = require("node:path");
const { spawnSync } = require("node:child_process");

const desktopDir = path.resolve(__dirname, "..");
const rootLockPath = path.join(desktopDir, "package-lock.json");
const hiddenLockPath = path.join(desktopDir, "node_modules", ".package-lock.json");

function isRecord(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function readLockPackages(filePath) {
  try {
    const data = JSON.parse(fs.readFileSync(filePath, "utf8"));
    if (!isRecord(data) || data.lockfileVersion !== 3 || !isRecord(data.packages)) return null;
    return data.packages;
  } catch {
    return null;
  }
}

// * Lock keys are relative posix paths rooted at node_modules; reject traversal and ADS separators.
function isPackageKey(key) {
  if (typeof key !== "string" || !key.startsWith("node_modules/")) return false;
  if (key.includes("\\") || key.includes("\0") || key.includes(":")) return false;
  return key.split("/").every((part) => part !== "" && part !== "." && part !== "..");
}

function checkInstalledPackage(key, expected, hiddenEntry) {
  if (!isRecord(hiddenEntry)) return `invalid hidden lockfile entry for ${key}`;
  if (expected.version !== hiddenEntry.version
    || expected.integrity !== hiddenEntry.integrity
    || expected.resolved !== hiddenEntry.resolved) {
    return `lock metadata mismatch for ${key}`;
  }
  const packageDir = path.resolve(desktopDir, ...key.split("/"));
  const relative = path.relative(desktopDir, packageDir);
  if (!relative || relative.startsWith("..") || path.isAbsolute(relative)) {
    return `package path escapes desktop directory: ${key}`;
  }
  let installed;
  try {
    installed = JSON.parse(fs.readFileSync(path.join(packageDir, "package.json"), "utf8"));
  } catch {
    return `installed package.json is missing or unreadable for ${key}`;
  }
  if (!isRecord(installed)) return `installed package.json is invalid for ${key}`;
  if (typeof expected.version === "string" && installed.version !== expected.version) {
    return `installed version mismatch for ${key}`;
  }
  return null;
}

function findStaleReason() {
  const rootPackages = readLockPackages(rootLockPath);
  if (!rootPackages) return "package-lock.json is missing or is not a valid v3 lockfile";
  const hiddenPackages = readLockPackages(hiddenLockPath);
  if (!hiddenPackages) return "node_modules/.package-lock.json is missing or is not a valid v3 lockfile";

  for (const key of Object.keys(hiddenPackages)) {
    if (key === "") continue;
    if (!isPackageKey(key) || !Object.hasOwn(rootPackages, key) || !isRecord(hiddenPackages[key])) {
      return `unexpected entry in hidden lockfile: ${key}`;
    }
  }

  for (const key of Object.keys(rootPackages)) {
    if (key === "") continue;
    const expected = rootPackages[key];
    if (!isPackageKey(key) || !isRecord(expected)) {
      return `invalid root lockfile entry: ${key}`;
    }
    if (!Object.hasOwn(hiddenPackages, key)) {
      if (expected.optional === true || expected.devOptional === true) continue;
      return `required package is missing from hidden lockfile: ${key}`;
    }
    const problem = checkInstalledPackage(key, expected, hiddenPackages[key]);
    if (problem) return problem;
  }
  return null;
}

function installEnv() {
  const env = {};
  for (const [key, value] of Object.entries(process.env)) {
    const upper = key.toUpperCase();
    if (upper === "NODE_ENV" || upper === "NPM_CONFIG_OMIT" || upper === "NPM_CONFIG_INCLUDE") continue;
    env[key] = value;
  }
  // * --include=dev and a non-production NODE_ENV override production omit settings on any case spelling.
  env.NODE_ENV = "development";
  return env;
}

function main() {
  const stale = findStaleReason();
  if (!stale) return;
  const npmExecPath = process.env.npm_execpath;
  if (typeof npmExecPath !== "string" || !npmExecPath.trim()) {
    throw new Error(`Desktop dependencies are stale (${stale}) and npm_execpath is missing; run through npm.`);
  }
  console.log(`Desktop dependencies are stale (${stale}); running npm ci --include=dev.`);
  const result = spawnSync(process.execPath, [npmExecPath, "ci", "--include=dev"], {
    cwd: desktopDir,
    env: installEnv(),
    stdio: "inherit",
    shell: false,
    windowsHide: true,
  });
  if (result.error) throw new Error(`npm ci failed to start: ${result.error.message}`);
  if (result.status !== 0) {
    throw new Error(`npm ci --include=dev failed with exit ${result.status ?? result.signal}`);
  }
  const after = findStaleReason();
  if (after) throw new Error(`Desktop dependencies are still stale after npm ci: ${after}`);
}

try {
  main();
} catch (error) {
  console.error(error instanceof Error ? error.message : String(error));
  process.exitCode = 1;
}
