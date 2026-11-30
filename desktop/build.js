// Builds this machine's Atlas app. No packager: a copy of the installed Electron, named Atlas, whose
// app is a one-line loader for this checkout's desktop/main.js. So a git pull updates the app's code
// (it restarts itself when it notices), and only a new Electron version needs this run again.
//
//   node build.js                      build it (Windows: dist\Atlas-win, Mac: ~/Applications/Atlas.app)
//   node build.js --server <https url> on the Mac: the laptop's address, saved in the app's settings
//   node build.js --start              then (re)start it
//
// Needs no admin rights on either machine. On the Mac it is ad-hoc signed with a fixed designated
// requirement (identifier com.atlas.desktop), so macOS keeps its microphone permission across rebuilds.
const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFileSync, spawn } = require('child_process');

const MAC = process.platform === 'darwin';
const HERE = __dirname;
const ELECTRON = path.join(HERE, 'node_modules', 'electron', 'dist');
const ID = 'com.atlas.desktop';
const arg = (name) => { const i = process.argv.indexOf(name); return i > 0 ? process.argv[i + 1] || true : null; };
const run = (cmd, args) => execFileSync(cmd, args, { stdio: 'inherit' });

if (!fs.existsSync(ELECTRON)) { console.error('Electron is not installed here: run "npm ci" in desktop/ first.'); process.exit(1); }
const { version } = require('./package.json');

function loader(appDir) {
  fs.mkdirSync(appDir, { recursive: true });
  fs.writeFileSync(path.join(appDir, 'package.json'),
    JSON.stringify({ name: 'atlas-desktop', productName: 'Atlas', version, main: 'index.js' }, null, 2) + '\n');
  fs.writeFileSync(path.join(appDir, 'index.js'),
    '// The Atlas app\'s code lives in the repo checkout, so a git pull updates it (see desktop/build.js).\n'
    + `require(${JSON.stringify(path.join(HERE, 'main.js'))});\n`);
}

function stopRunning() {
  try {
    if (MAC) execFileSync('pkill', ['-f', 'Atlas.app/Contents/MacOS']);
    else execFileSync('taskkill', ['/IM', 'Atlas.exe', '/F'], { stdio: 'ignore' });
  } catch { /* not running */ }
}

function buildWindows() {
  const out = path.join(HERE, 'dist', 'Atlas-win');
  stopRunning();
  fs.rmSync(out, { recursive: true, force: true });
  fs.cpSync(ELECTRON, out, { recursive: true });
  fs.renameSync(path.join(out, 'electron.exe'), path.join(out, 'Atlas.exe'));   // so Task Manager says Atlas
  fs.rmSync(path.join(out, 'resources', 'default_app.asar'), { force: true });
  loader(path.join(out, 'resources', 'app'));
  // A Start menu shortcut, per user: no admin.
  const lnk = path.join(process.env.APPDATA, 'Microsoft', 'Windows', 'Start Menu', 'Programs', 'Atlas.lnk');
  const ps = `$s = (New-Object -ComObject WScript.Shell).CreateShortcut('${lnk}'); $s.TargetPath = '${path.join(out, 'Atlas.exe')}';`
    + ` $s.WorkingDirectory = '${out}'; $s.Description = 'Atlas'; $s.Save()`;
  run('powershell', ['-NoProfile', '-Command', ps]);
  return path.join(out, 'Atlas.exe');
}

function buildMac() {
  const dist = path.join(HERE, 'dist'), app = path.join(dist, 'Atlas.app');
  const C = path.join(app, 'Contents');
  fs.rmSync(app, { recursive: true, force: true });
  fs.mkdirSync(dist, { recursive: true });
  run('cp', ['-R', path.join(ELECTRON, 'Electron.app'), app]);          // cp keeps the frameworks' symlinks
  fs.rmSync(path.join(C, 'Resources', 'default_app.asar'), { force: true });
  loader(path.join(C, 'Resources', 'app'));
  const plist = path.join(C, 'Info.plist');
  const set = (key, type, value) => run('plutil', ['-replace', key, '-' + type, value, plist]);
  set('CFBundleIdentifier', 'string', ID);
  set('CFBundleName', 'string', 'Atlas');
  set('CFBundleDisplayName', 'string', 'Atlas');
  set('LSUIElement', 'bool', 'true');                                    // menu bar only, no Dock icon
  set('NSMicrophoneUsageDescription', 'string', 'Atlas listens when you click the orb or press its shortcut, and sends what you say to your laptop.');
  // The app icon, from the HUD's own.
  const set_ = path.join(os.tmpdir(), 'atlas.iconset');
  fs.rmSync(set_, { recursive: true, force: true }); fs.mkdirSync(set_);
  for (const s of [16, 32, 128, 256, 512]) {
    run('sips', ['-z', String(s), String(s), path.join(HERE, '..', 'ui', 'icon.png'), '--out', path.join(set_, `icon_${s}x${s}.png`)]);
    run('sips', ['-z', String(s * 2), String(s * 2), path.join(HERE, '..', 'ui', 'icon.png'), '--out', path.join(set_, `icon_${s}x${s}@2x.png`)]);
  }
  run('iconutil', ['-c', 'icns', set_, '-o', path.join(C, 'Resources', 'electron.icns')]);
  // Ad-hoc signature with a fixed designated requirement: macOS ties permissions to that requirement,
  // and a plain ad-hoc signature's changes with every build, which would ask for the mic again each time.
  run('xattr', ['-cr', app]);
  run('codesign', ['--force', '--deep', '--sign', '-', app]);
  run('codesign', ['--force', '--sign', '-', '-r=designated => identifier "' + ID + '"', '--identifier', ID, app]);
  // Install for this user (no admin): ~/Applications, where Spotlight and Launchpad find it.
  const dest = path.join(os.homedir(), 'Applications', 'Atlas.app');
  stopRunning();
  fs.mkdirSync(path.dirname(dest), { recursive: true });
  fs.rmSync(dest, { recursive: true, force: true });
  run('ditto', [app, dest]);
  return dest;
}

const built = MAC ? buildMac() : buildWindows();
console.log('built ' + built);

const server = arg('--server');
if (typeof server === 'string') {
  const dir = MAC ? path.join(os.homedir(), 'Library', 'Application Support', 'Atlas') : path.join(process.env.APPDATA, 'Atlas');
  const f = path.join(dir, 'settings.json');
  let s = {}; try { s = JSON.parse(fs.readFileSync(f, 'utf8')); } catch { /* new */ }
  s.server = server.replace(/\/$/, '');
  fs.mkdirSync(dir, { recursive: true }); fs.writeFileSync(f, JSON.stringify(s, null, 2));
  console.log('server set to ' + s.server);
}
if (arg('--start')) {
  if (MAC) spawn('open', [built], { detached: true, stdio: 'ignore' }).unref();
  else spawn(built, [], { detached: true, stdio: 'ignore' }).unref();
  console.log('started');
}
