project('vortex-profiling', 'c', version: '1.1.0', meson_version: '>=1.1')

python = import('python').find_installation('python3')
probe = executable(
  'output-info',
  'output-info.c',
  dependencies: dependency('wayland-client'),
)

entrypoint = files('profile-compare.sh.in')
runner_config = configuration_data()
runner_config.set('PYTHON', python.full_path())
runner_config.set('RUNNER', meson.current_source_dir() / 'profile_compare.py')
runner_config.set('PROBE', probe.full_path())
runner_config.set('BUILD', meson.global_build_root())
