import os
import sqlite3
import tempfile
import time
import unittest

import backup

DAY = 86400


class BackupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db, self.out = os.path.join(tmp.name, 'm.sqlite'), os.path.join(tmp.name, 'backups')
        self.con = sqlite3.connect(self.db)
        self.addCleanup(self.con.close)
        self.con.execute('PRAGMA journal_mode=WAL')
        self.con.execute('CREATE TABLE t(x)')
        self.con.execute('INSERT INTO t VALUES(42)')
        self.con.commit()  # stays in the WAL while this connection is open
        self.now = time.mktime((2027, 1, 4, 15, 0, 0, 0, 0, -1))

    def test_contents_and_schedule(self):
        f = backup.run_if_due(self.db, self.out, self.now)
        self.assertEqual(os.listdir(self.out), ['metrics-2027-01-04.sqlite'])
        copy = sqlite3.connect(f)
        self.assertEqual(copy.execute('SELECT x FROM t').fetchone(), (42,))
        copy.close()
        self.assertIsNone(backup.run_if_due(self.db, self.out, self.now + 6 * DAY))
        self.assertIsNotNone(backup.run_if_due(self.db, self.out, self.now + 7 * DAY))

    def test_keeps_newest_and_leaves_other_files(self):
        os.makedirs(self.out)
        open(os.path.join(self.out, 'mine.sqlite'), 'w').close()
        for week in range(backup.KEEP + 3):
            self.assertIsNotNone(backup.run_if_due(self.db, self.out, self.now + week * 7 * DAY))
        self.assertEqual(len(backup.existing(self.out)), backup.KEEP)
        self.assertTrue(backup.existing(self.out)[0].endswith('2027-01-25.sqlite'))
        self.assertIn('mine.sqlite', os.listdir(self.out))

    def test_failure_leaves_nothing_behind(self):
        with open(self.db + '.bad', 'w') as f:
            f.write('not a database' * 100)
        with self.assertRaises(sqlite3.DatabaseError):
            backup.run_if_due(self.db + '.bad', self.out, self.now)
        self.assertEqual(os.listdir(self.out), [])


if __name__ == '__main__':
    unittest.main()
