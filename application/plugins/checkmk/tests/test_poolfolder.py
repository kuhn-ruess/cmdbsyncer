"""
Unit tests for checkmk poolfolder module
"""
# pylint: disable=missing-function-docstring,protected-access,unused-argument
import unittest
from unittest.mock import ANY, Mock, patch

from application.plugins.checkmk.inits import (
    reset_folderpool, sync_folderpools,
)
from application.plugins.checkmk.poolfolder import get_folder, remove_seat


class TestSyncFolderpools(unittest.TestCase):
    """sync_folderpools recounts the seats"""

    @patch('application.plugins.checkmk.inits.CheckmkFolderPool')
    @patch('application.plugins.checkmk.inits.Host')
    def test_counts_and_resets_an_empty_pool(self, host_cls, pool_cls):
        used = Mock(folder_name='/used', folder_seats_taken=5)
        empty = Mock(folder_name='/empty', folder_seats_taken=3)
        pool_cls.objects.return_value = [used, empty]
        host_cls.get_export_hosts.return_value = [
            Mock(folder='/used'), Mock(folder='/used'), Mock(folder='/regular'), Mock(folder=None),
        ]

        sync_folderpools()

        self.assertEqual(used.folder_seats_taken, 2)
        used.save.assert_called_once()
        self.assertEqual(empty.folder_seats_taken, 0)
        empty.save.assert_called_once()


class TestGetFolder(unittest.TestCase):
    """Tests for get_folder"""

    @patch('application.plugins.checkmk.poolfolder.CheckmkFolderPool')
    @patch('application.plugins.checkmk.poolfolder._get_folders')
    def test_returns_folder_with_free_seat(self, mock_get_folders, mock_pool):
        mock_folder = Mock()
        mock_folder.folder_name = '/pool1'
        mock_folder.folder_seats = 5
        mock_get_folders.return_value = [mock_folder]
        mock_pool.objects.return_value = Mock()
        mock_pool.objects.return_value.update_one.return_value = 1

        result = get_folder()
        self.assertEqual(result, mock_folder)
        mock_folder.reload.assert_called_once()

    @patch('application.plugins.checkmk.poolfolder.CheckmkFolderPool')
    @patch('application.plugins.checkmk.poolfolder._get_folders')
    def test_returns_false_when_no_free_seat(self, mock_get_folders, mock_pool):
        mock_folder = Mock()
        mock_folder.folder_name = '/pool1'
        mock_folder.folder_seats = 5
        mock_get_folders.return_value = [mock_folder]
        mock_pool.objects.return_value = Mock()
        mock_pool.objects.return_value.update_one.return_value = 0

        result = get_folder()
        self.assertFalse(result)

    @patch('application.plugins.checkmk.poolfolder._get_folders')
    def test_returns_false_when_no_folders(self, mock_get_folders):
        mock_get_folders.return_value = []
        result = get_folder()
        self.assertFalse(result)


class TestRemoveSeat(unittest.TestCase):
    """Tests for remove_seat"""

    @patch('application.plugins.checkmk.poolfolder.CheckmkFolderPool')
    def test_decrements_taken(self, mock_pool):
        mock_folder = Mock()
        mock_folder.folder_seats_taken = 3
        mock_pool.objects.get.return_value = mock_folder

        remove_seat('/pool1')

        self.assertEqual(mock_folder.folder_seats_taken, 2)
        mock_folder.save.assert_called_once()

    @patch('application.plugins.checkmk.poolfolder.CheckmkFolderPool')
    def test_does_not_go_below_zero(self, mock_pool):
        mock_folder = Mock()
        mock_folder.folder_seats_taken = 0
        mock_pool.objects.get.return_value = mock_folder

        remove_seat('/pool1')

        self.assertEqual(mock_folder.folder_seats_taken, 0)
        mock_folder.save.assert_not_called()


class TestResetFolderPool(unittest.TestCase):
    """Tests for reset_folderpool (single pool)"""

    @patch('application.plugins.checkmk.inits.Host')
    def test_clears_own_hosts_counter_and_cache(self, mock_host):
        folder = Mock()
        folder.folder_name = '/pool1'
        folder.folder_seats_taken = 7
        mock_host.objects.return_value.count.return_value = 3

        self.assertEqual(reset_folderpool(folder), 3)

        # Only the hosts of this pool, and their rule cache goes with the
        # lock — the cached outcome carries the old folder otherwise.
        mock_host.objects.assert_called_once_with(folder='/pool1')
        mock_host.objects.return_value.update.assert_called_once_with(
            unset__folder=1, set__cache={}, __raw__=ANY)
        self.assertEqual(folder.folder_seats_taken, 0)
        folder.save.assert_called_once()


if __name__ == '__main__':
    unittest.main(verbosity=2)
