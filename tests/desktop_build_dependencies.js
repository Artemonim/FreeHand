// Exercise the builder's actual glob consumers: a security override must not silently change packaged files.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { createRequire } = require("node:module");
const root = path.resolve(__dirname, "..", "desktop");
const desktopRequire = createRequire(path.join(root, "package.json"));
const builderRequire = createRequire(desktopRequire.resolve("app-builder-lib"));
const universalRequire = createRequire(builderRequire.resolve("@electron/universal"));
const { FileMatcher } = builderRequire("./fileMatcher");
const config = desktopRequire("./package.json");
assert.deepEqual(config.build.win.target, ["nsis"]);
assert.equal(config.build.extraResources[0].to, "freehand");

const files = new FileMatcher(root, "/unused-output", (value) => value, config.build.files).createFilter();
const stat = { isDirectory: () => false };
for (const name of config.build.files) {
  assert.equal(files(path.join(root, name), stat), true, `Missing packaged file: ${name}`);
}
for (const name of [".env", "README.md", "package-lock.json", "node_modules/electron/index.js"]) {
  assert.equal(files(path.join(root, name), stat), false, `Unexpected packaged file: ${name}`);
}
const sounds = fs.readdirSync(path.join(root, "sounds")).filter((name) => name.endsWith(".wav")).sort();
assert.ok(sounds.includes("done.wav") && sounds.includes("question.wav"), "Expected both notice recordings");
const unpacked = new FileMatcher(root, "/unused-output", (value) => value, config.build.asarUnpack).createFilter();
for (const name of sounds) {
  const file = path.join(root, "sounds", name);
  assert.equal(files(file, stat), true, `Missing packaged sound: sounds/${name}`);
  assert.equal(unpacked(file, stat), true, `Sound is not unpacked: sounds/${name}`);
}
const resources = new FileMatcher(root, "/unused-output", (value) => value,
  ["**/*", "!**/*.tmp"]).createFilter();
assert.equal(resources(path.join(root, "runtime/.hidden/data.json"), stat), true);
assert.equal(resources(path.join(root, "runtime/with spaces/freehand"), stat), true);
assert.equal(resources(path.join(root, "runtime/ignored.tmp"), stat), false);
for (const load of [builderRequire, universalRequire]) {
  const { minimatch, Minimatch } = load("minimatch");
  assert.equal(minimatch("Frameworks/example.node", "*.node", { matchBase: true }), true);
  assert.equal(minimatch("Frameworks/example.dylib", "*.node", { matchBase: true }), false);
  assert.equal(new Minimatch("**/*", { dot: true }).match("nested/.hidden"), true);
}
// * Keep every semver 7.x copy at or above the security override's 7.8.6 floor.
const semver = desktopRequire("semver");
const semverAtLeastSafe = (version) => semver.gte(version, "7.8.6");
const lock = JSON.parse(fs.readFileSync(path.join(root, "package-lock.json"), "utf8"));
const semverPackages = Object.entries(lock.packages || {})
  .filter(([location]) => location === "node_modules/semver"
    || location.endsWith("/node_modules/semver"));
assert.ok(semverPackages.length > 0, "Expected semver in the desktop lockfile");
for (const [location, entry] of semverPackages) {
  if (String(entry.version).startsWith("7.")) {
    assert.ok(semverAtLeastSafe(entry.version),
      `Vulnerable semver ${entry.version} at ${location}; expected >= 7.8.6`);
  }
}
const updaterRequire = createRequire(desktopRequire.resolve("electron-updater"));
for (const [consumer, load] of [["desktop", desktopRequire], ["app-builder-lib", builderRequire],
  ["electron-updater", updaterRequire]]) {
  const version = load("semver/package.json").version;
  assert.ok(semverAtLeastSafe(version),
    `${consumer} resolves semver ${version}; expected >= 7.8.6`);
}
const spawn = desktopRequire("cross-spawn");
const child = spawn.sync(process.execPath, ["-e", "process.stdout.write(process.argv[1])", "literal a & b"],
  { encoding: "utf8", windowsHide: true });
assert.equal(child.status, 0, child.stderr);
assert.equal(child.stdout, "literal a & b");
async function validateLinuxPackageMetadata() {
  const { AppInfo } = builderRequire("./appInfo");
  const FpmTarget = builderRequire("./targets/FpmTarget").default;
  const { validateConfiguration } = builderRequire("./util/config/config");
  await validateConfiguration(config.build);
  const info = { metadata: config, config: config.build };
  for (const name of ["deb", "rpm"]) {
    assert.ok(config.build.linux.target.includes(name));
    const target = Object.create(FpmTarget.prototype);
    target.packager = { info, appInfo: new AppInfo(info) };
    target.options = { ...config.build.linux, ...config.build[name] };
    // Exercise the FPM metadata gate before downloading or building either installer format.
    assert.deepEqual(await target.checkOptions(), {
      name: config.name,
      maintainer: config.author,
      vendor: config.author,
      url: "https://github.com/microsoft/FreeHand",
    });
  }
}
validateLinuxPackageMetadata().then(() => {
  console.log("Desktop build dependency contracts passed.");
}).catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
