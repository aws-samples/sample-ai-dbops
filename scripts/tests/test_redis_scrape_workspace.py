import importlib.util
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def _run_argv(argv, **kwargs):
    """Run a test-built argv list via subprocess.run (list form only, never a shell string).

    Every argv in this file is assembled from fixed test values and repository paths.
    """
    if isinstance(argv, (str, bytes)):
        raise TypeError("argv must be a sequence of arguments, not a command string")
    positional = [argv]
    return subprocess.run(*positional, **kwargs)



class RedisScrapeWorkspaceTest(unittest.TestCase):
    def test_wrapper_import_with_only_scripts_on_module_search_path(self):
        code = (
            "import sys; before = list(sys.path); "
            "sys.path.insert(0, sys.argv[1]); import dbops_redis_scrape as wrapper; "
            "assert sys.path == [sys.argv[1], *before]; "
            "wrapper.main(['endpoints', '--indent', '8'])"
        )
        result = _run_argv([sys.executable, '-I', '-c', code, str(ROOT / 'scripts')],
                                capture_output=True)
        expected = _run_argv([sys.executable, str(ROOT / 'installer/scripts/dbops_redis_scrape.py'),
                                   'endpoints', '--indent', '8'], capture_output=True, check=True)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))
        self.assertEqual(result.stdout, expected.stdout)
        self.assertEqual(result.stderr, b'')

    def test_installer_scrape_cli_is_executable_in_central_workspace(self):
        spec = importlib.util.spec_from_file_location(
            'redis_scrape_workspace', ROOT / 'unified-console/central_workspace.py')
        workspace = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(workspace)
        view = workspace.release_view(ROOT)
        self.assertEqual(view['deploy.sh'], (ROOT / 'installer/deploy.sh').read_bytes())
        calls = re.findall(
            r'python3 "\$\{SCRIPT_DIR\}/(scripts/dbops_redis_scrape\.py)" (endpoints|pod) --indent (\d+)',
            view['deploy.sh'].decode('utf-8'))
        self.assertEqual(len(calls), 1)
        relative, source, indent = calls[0]
        self.assertTrue(relative in view, relative)
        module = 'scripts/lib/dbops_redis_scrape.py'
        self.assertIn(module, view)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in (relative, module):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(view[name])
            process = _run_argv(
                [sys.executable, str(root / relative), source, '--indent', indent],
                capture_output=True, check=False)
        self.assertEqual(process.returncode, 0, process.stderr.decode('utf-8', 'replace'))
        expected = _run_argv(
            [sys.executable, str(ROOT / 'installer/scripts/dbops_redis_scrape.py'),
             source, '--indent', indent], capture_output=True, check=True)
        self.assertEqual(process.stdout, expected.stdout)


    def test_interval_cli_in_installer_and_central_workspace(self):
        spec = importlib.util.spec_from_file_location(
            'redis_interval_workspace', ROOT / 'unified-console/central_workspace.py')
        workspace = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(workspace)
        view = workspace.release_view(ROOT)
        script = 'scripts/dbops-intervals.py'
        package = ['scripts/lib/dbops_intervals/' + name for name in
                   ('__init__.py', '__main__.py', 'cli.py', 'config.py', 'render.py')]
        dependencies = [script, *package, 'scripts/lib/dbops_assignments.py']
        for rel in dependencies:
            self.assertIn(rel, view)
            self.assertEqual((ROOT / 'installer' / rel).read_bytes(), (ROOT / rel).read_bytes(), rel)
        root_calls = re.findall(r'\$\{REPO_DIR\}/(scripts/dbops-intervals\.py)',
                                view['scripts/central-sync.sh'].decode('utf-8'))
        self.assertEqual(root_calls, [script, script])
        installer_calls = re.findall(r'\$\{REPO_DIR\}/(scripts/dbops-intervals\.py)',
                                     (ROOT / 'installer/scripts/central-sync.sh').read_text(encoding='utf-8'))
        self.assertEqual(installer_calls, [])
        with tempfile.TemporaryDirectory() as directory:
            for label, contents in (('installer', {rel: (ROOT / 'installer' / rel).read_bytes()
                                                     for rel in dependencies}),
                                    ('workspace', {rel: view[rel] for rel in dependencies})):
                layout = Path(directory) / label
                for rel, body in contents.items():
                    target = layout / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(body)
                config = layout / 'custom-metrics/monitoring-config.yaml'
                config.parent.mkdir(parents=True, exist_ok=True)
                config.write_text('tiers:\n  realtime: {interval: 10, unit: seconds}\n'
                                  '  standard: {interval: 1, unit: minutes}\n'
                                  '  deep: {interval: 1, unit: hours}\n'
                                  'engine_tiers:\n  redis: {realtime: 7}\n', encoding='utf-8')
                cli = [sys.executable, str(layout / script), '--config', str(config), '--require-config']
                params = _run_argv([*cli, 'scrape-params', 'redis'], capture_output=True, text=True)
                self.assertEqual((params.returncode, params.stdout, params.stderr),
                                 (0, 'SCRAPE_INTERVAL=7s\nSCRAPE_TIMEOUT=5s\n', ''), label)
                source = layout / 'custom-metrics/redis/realtime.yaml'
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text('INFO all\n', encoding='utf-8')
                render = _run_argv([*cli, 'render', 'redis', 'realtime', str(source)],
                                        capture_output=True, text=True)
                self.assertEqual((render.returncode, render.stdout, render.stderr),
                                 (0, 'INFO all\n', ''), label)


if __name__ == '__main__':
    unittest.main()
