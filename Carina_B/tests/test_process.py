import sys
import unittest

from Carina_B.carina_b.process import run_process


class ProcessTests(unittest.TestCase):
    def test_stdin_stdout_and_nonzero_exit_are_actual_process_results(self):
        good = run_process([sys.executable, '-c', 'import sys; print(sys.stdin.read()[::-1])'], 'abc', timeout=2)
        self.assertEqual(good['status'], 'ok')
        self.assertEqual(good['stdout'], 'cba\n')
        bad = run_process([sys.executable, '-c', 'raise SystemExit(3)'], timeout=2)
        self.assertEqual(bad['status'], 'runtime_error')
        self.assertEqual(bad['returncode'], 3)

    def test_timeout_and_output_limit_stop_the_process(self):
        timeout = run_process([sys.executable, '-c', 'while True: pass'], timeout=.1)
        self.assertEqual(timeout['status'], 'timeout')
        limited = run_process([sys.executable, '-c', 'import sys; sys.stdout.write("x"*100000)'], timeout=2, output_limit=1024)
        self.assertEqual(limited['status'], 'output_limit')
        self.assertLessEqual(len(limited['stdout'].encode()), 1024)


if __name__ == '__main__':
    unittest.main()
