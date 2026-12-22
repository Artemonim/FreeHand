// Exercise the builder's actual glob consumers: a security override must not silently change packaged files.
const assert = require("node:assert/strict");
const childProcess = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { createRequire } = require("node:module");
const root = path.resolve(__dirname, "..", "desktop");
const desktopRequire = createRequire(path.join(root, "package.json"));
const builderRequire = createRequire(desktopRequire.resolve("app-builder-lib"));
const osxSignRequire = createRequire(desktopRequire.resolve("@electron/osx-sign"));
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
async function validatePlistConsumers() {
  assert.equal(config.overrides["plist@<5.0.1"], "5.0.1");
  assert.equal(config.dependencies.plist, undefined, "plist must remain a build-only override");
  const plistPackages = Object.entries(lock.packages || {})
    .filter(([location]) => location === "node_modules/plist"
      || location.endsWith("/node_modules/plist"));
  assert.ok(plistPackages.length > 0, "Expected plist in the desktop lockfile");
  assert.ok(lock.packages && lock.packages["node_modules/plist"],
    "Expected the hoisted plist package in the lockfile");
  for (const [location, entry] of plistPackages) {
    assert.ok(semver.gte(String(entry.version), "5.0.1"),
      `Vulnerable plist ${entry.version} at ${location}; expected >= 5.0.1`);
  }

  const consumers = [
    ["desktop", desktopRequire],
    ["app-builder-lib", builderRequire],
    ["@electron/osx-sign", osxSignRequire],
    ["@electron/universal", universalRequire],
  ];
  const lockedPlistRoot = path.join(root, "node_modules", "plist");
  const resolvedPlists = [];
  for (const [consumer, load] of consumers) {
    const resolved = load.resolve("plist");
    const relative = path.relative(lockedPlistRoot, resolved);
    const outside = relative === ".." || relative.startsWith(`..${path.sep}`) || path.isAbsolute(relative);
    assert.ok(relative && !outside, `${consumer} resolves plist outside the lockfile root: ${resolved}`);
    resolvedPlists.push(fs.realpathSync(resolved));
    const plist = load("plist");
    assert.equal(typeof plist.parse, "function", `${consumer} cannot load named plist.parse`);
    assert.equal(typeof plist.build, "function", `${consumer} cannot load named plist.build`);
  }
  assert.equal(new Set(resolvedPlists).size, 1, "Consumers must resolve one patched plist copy");

  assert.equal(typeof desktopRequire("app-builder-lib").build, "function");
  assert.equal(typeof desktopRequire("@electron/osx-sign").signApp, "function");
  assert.equal(typeof desktopRequire("@electron/universal").makeUniversalApp, "function");

  const infoPlist = {
    CFBundleName: "FreeHand & <Reborn> \"quoted\" 'literal'",
    CFBundleDisplayName: "FreeHand Ω",
    ElectronAsarIntegrity: {
      "Resources/app.asar": { algorithm: "SHA256", hash: "0123456789abcdef" },
      "Resources/helper.asar": { algorithm: "SHA256", hash: "fedcba9876543210" },
    },
    NSHighResolutionCapable: true,
    LSBackgroundOnly: false,
    CFBundleDocumentTypes: [
      {
        CFBundleTypeName: "FreeHand & <Session>",
        CFBundleTypeExtensions: ["freehand", "json", "a&b"],
      },
    ],
  };
  const provisioningProfile = {
    Name: "FreeHand & <Development>",
    ProvisionedDevices: ["device-1", "device-2"],
    Entitlements: { "com.apple.security.app-sandbox": true },
  };
  const provisioningXml = `<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0">
<dict>
  <key>Name</key>
  <string>FreeHand &amp; &lt;Development&gt;</string>
  <key>ProvisionedDevices</key>
  <array>
    <string>device-1</string>
    <string>device-2</string>
  </array>
  <key>Entitlements</key>
  <dict>
    <key>com.apple.security.app-sandbox</key>
    <true/>
  </dict>
</dict>
</plist>`;

  const tempRoot = process.env.AGENTRELAY_TEMP || os.tmpdir();
  const tempDir = await fs.promises.mkdtemp(path.join(tempRoot, "freehand-plist-"));
  try {
    const { savePlistFile, parsePlistFile } = builderRequire("./util/plist");
    const infoPlistPath = path.join(tempDir, "Info.plist");
    await savePlistFile(infoPlistPath, infoPlist);
    assert.deepEqual(await parsePlistFile(infoPlistPath), infoPlist);

    for (const [consumer, load, fixture] of [
      ["@electron/osx-sign", osxSignRequire, provisioningProfile],
      ["@electron/universal", universalRequire, infoPlist],
    ]) {
      const plist = load("plist");
      assert.deepEqual(plist.parse(plist.build(fixture)), fixture,
        `${consumer} cannot round-trip its plist data through CommonJS`);
    }

    const originalExecFile = childProcess.execFile;
    try {
      // * Only the macOS security boundary is replaced so the real CommonJS default-import path runs offline.
      childProcess.execFile = (file, args, options, callback) => {
        if (file !== "security") {
          throw new Error(`Unexpected external command during plist test: ${file}`);
        }
        callback(null, provisioningXml, "");
      };
      const { getProvisioningProfile } = osxSignRequire("./util-provisioning-profiles");
      const profilePath = path.join(tempDir, "FreeHand.provisionprofile");
      const profile = await getProvisioningProfile(profilePath);
      assert.equal(profile.filePath, profilePath);
      assert.deepEqual(profile.message, provisioningProfile);
      assert.equal(profile.name, provisioningProfile.Name);
      assert.equal(profile.type, "development");
      assert.deepEqual(profile.platforms, ["darwin", "mas"]);
    } finally {
      childProcess.execFile = originalExecFile;
    }
  } finally {
    // * The relay owns its temporary directory; other runs remove only their own directory.
    if (!process.env.AGENTRELAY_TEMP) {
      await fs.promises.rm(tempDir, { recursive: true, force: true });
    }
  }
}

validateLinuxPackageMetadata().then(validatePlistConsumers).then(() => {
  console.log("Desktop build dependency contracts passed.");
}).catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
