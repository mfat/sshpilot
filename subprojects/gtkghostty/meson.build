# SPDX-License-Identifier: LGPL-2.1-or-later
# Copyright 2026 mFat <newmfat@gmail.com> and the gtkghostty contributors
project('gtkghostty', 'c',
  version: '0.11.0',
  license: 'LGPL-2.1-or-later',
  license_files: ['COPYING'],
  meson_version: '>= 1.1',
  default_options: ['c_std=c11', 'warning_level=2', 'buildtype=debugoptimized'],
)

gnome = import('gnome')

gtk = dependency('gtk4', version: '>= 4.14')

# Built in, libghostty-vt stays private: only gtkghostty's own functions are
# exported, so an application can load another copy without a clash.
vt_builtin = get_option('builtin_libghostty_vt')
vt_link_args = []
if vt_builtin
  if host_machine.system() == 'windows'
    error('builtin_libghostty_vt is for Linux and macOS; on Windows ship ghostty-vt.dll')
  endif
  libghostty_vt = declare_dependency(
    dependencies: dependency('libghostty-vt-static', version: '>= 1.0.0'),
    compile_args: '-DGHOSTTY_STATIC',
  )
  vt_link_args = host_machine.system() == 'darwin' ? ['-Wl,-exported_symbol,_gtk_ghostty_*'] : ['-Wl,--exclude-libs,ALL']
else
  libghostty_vt = dependency('libghostty-vt', version: '>= 1.0.0')
endif

cc = meson.get_compiler('c')
add_project_arguments(
  cc.get_supported_arguments('-Wno-unused-parameter', '-Wno-missing-field-initializers'),
  language: 'c',
)

subdir('src')

if get_option('introspection')
  subdir('tests')
endif

if get_option('documentation')
  subdir('docs/reference')
endif

if get_option('examples')
  subdir('examples')
endif
