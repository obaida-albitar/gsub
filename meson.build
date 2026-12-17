project(
  'gsub',
  version: '0.9',
  license: 'GPL-3.0-or-later',
  meson_version: '>= 0.63.0',
  default_options: [
    'warning_level=1',
  ],
)

# --- Dependencies / pkg-config ----------------------------------------------
dependency('libadwaita-1', version: '>= 1.8')
dependency('gtk4', version: '>= 4.14')
dependency('glib-2.0')

gnome = import('gnome')
i18n = import('i18n')

# --- Python -----------------------------------------------------------------
python = import('python').find_installation('python3')
python_dir = python.get_install_dir()

pkgdatadir = get_option('datadir') / 'gsub'

# --- blueprint-compiler -----------------------------------------------------
# blueprint-compiler is required to compile the .blp templates. It is normally
# provided by the distribution (e.g. `blueprint-compiler` on Fedora/Debian); on
# systems that vendor it as a meson subproject wrap, add the wrap file under
# subprojects/ and this find_program will pick it up automatically.
blueprint_compiler = find_program('blueprint-compiler', required: true)

# --- Compile .blp -> .ui ----------------------------------------------------
# Each template's .ui is produced by compiling its .blp. The generated .ui files
# become inputs to the gresource (sourced from the build directory).
blueprints_dir = meson.current_source_dir() / 'data' / 'blueprints'

blueprint_names = [
  'window',
  'home-screen',
  'batch-confirm-dialog',
  'batch-operations-panel',
  'batch-file-row',
  'time-shift',
  'bulk-apply-style',
  'track-selection',
  'ass-info',
  'ass-styles',
  'video-player',
  'editor-panel',
  'subtitle-list-row',
  'subtitle-list',
  'batch-file-list',
  'compatibility-panel',
  'style-props-editor',
  'batch-style-props',
  'batch-rename-dialog',
  'preferences-dialog',
]

compiled_ui = []
foreach name : blueprint_names
  ui = custom_target(
    name + '.ui',
    input: blueprints_dir / (name + '.blp'),
    output: name + '.ui',
    command: [blueprint_compiler, 'compile', '--output', '@OUTPUT@', '@INPUT@'],
  )
  compiled_ui += ui
endforeach

# --- gresource --------------------------------------------------------------
# For a Python project we cannot use gnome.compile_resources (it emits C source
# requiring a C compiler). Instead we invoke glib-compile-resources directly to
# produce a binary gsub.gresource blob from the manifest + compiled .ui files.
glib_compile_resources = find_program('glib-compile-resources')
gresource_xml = meson.current_source_dir() / 'data' / 'gsub.gresource.xml'

gresource = custom_target(
  'gsub.gresource',
  input: gresource_xml,
  output: 'gsub.gresource',
  command: [
    glib_compile_resources,
    '--target', '@OUTPUT@',
    '--sourcedir', meson.current_build_dir(),   # finds the compiled .ui files
    '--sourcedir', meson.current_source_dir() / 'data',  # finds style.css + svg
    '@INPUT@',
  ],
  depends: compiled_ui,
  install: true,
  install_dir: pkgdatadir,
)

# --- Application icon & desktop file ----------------------------------------
app_id = 'io.github.obaidaalbitar.gsub'
icon_dir = get_option('datadir') / 'icons' / 'hicolor' / 'scalable' / 'apps'
install_data('data' / app_id + '.svg', install_dir: icon_dir, rename: app_id + '.svg')

desktop_dir = get_option('datadir') / 'applications'
install_data('data' / app_id + '.desktop', install_dir: desktop_dir)

metainfo_dir = get_option('datadir') / 'metainfo'
install_data('data' / app_id + '.metainfo.xml', install_dir: metainfo_dir)

# --- Launcher script --------------------------------------------------------
# The desktop file runs `gsub`. A pip install provides that command via
# console_scripts; a pure meson install provides it via this wrapper, which
# runs the entry point with the same interpreter the package was installed for.
launcher_conf = configuration_data()
launcher_conf.set('PYTHON', python.full_path())
configure_file(
  input: 'bin' / 'gsub.in',
  output: 'gsub',
  configuration: launcher_conf,
  install: true,
  install_dir: get_option('bindir'),
  install_mode: 'rwxr-xr-x',
)

# --- Python package ---------------------------------------------------------
# Install the whole gsub package into the system/venv site-packages.
fs = import('fs')

# Enumerate every .py in the package so the install set is explicit and
# __pycache__ artifacts are never picked up.
package_files = run_command(
  python,
  ['-c', 'import os,sys; r="gsub"; out=[];\n'
          + '[out.append(os.path.relpath(os.path.join(d,f), r)) for d,_,fs in os.walk(r) for f in fs if f.endswith(".py")]\n'
          + 'print("\\n".join(out))'],
  check: true,
).stdout().strip().split('\n')

foreach src : package_files
  install_data(
    meson.current_source_dir() / 'gsub' / src,
    install_dir: python_dir / 'gsub' / fs.parent(src),
    rename: fs.name(src),
  )
endforeach

# Inject the configured localedir into the installed package so custom
# Meson prefixes (--prefix=/opt/gsub) discover translations without relying
# on XDG_DATA_DIRS.
localedir_abs = get_option('prefix') / get_option('localedir')
custom_target(
  '_build_config.py',
  output: '_build_config.py',
  command: [
    python,
    '-c',
    'import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('
    + 'f"LOCALEDIR = {sys.argv[2]!r}" + chr(10), encoding="utf-8")',
    '@OUTPUT@',
    localedir_abs,
  ],
  install: true,
  install_dir: python_dir / 'gsub',
)

# --- Translations -----------------------------------------------------------
subdir('po')

# --- Post-install -----------------------------------------------------------
# Refresh icon and desktop caches after install. No glib_compile_schemas: the
# app installs no GSettings schemas, and glib-compile-schemas fails when the
# schemas directory does not exist.
gnome.post_install(
  gtk_update_icon_cache: true,
  update_desktop_database: true,
)

# --- Tests ------------------------------------------------------------------
test('pytest',
  python,
  args: ['-m', 'pytest', meson.current_source_dir() / 'tests'],
  workdir: meson.current_source_dir(),
  env: {'PYTHONPATH': meson.current_source_dir()},
  timeout: 180,
)
