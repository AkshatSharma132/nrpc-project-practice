# tests/test_extract.py

import sys
import os

# Allow importing the main script from the parent folder
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from importlib import import_module

# Import the module (note: hyphens aren't valid in import names, so use importlib)
extract = import_module("nrpc-data-extract-0")


def test_process_choice_single_table():
    tables = ["frequency_master", "frequency_pivoted", "frequency_long"]
    result = extract.process_choice("1", tables)
    assert result == ["frequency_master"]


def test_process_choice_multiple_tables():
    tables = ["frequency_master", "frequency_pivoted", "frequency_long"]
    result = extract.process_choice("1,3", tables)
    assert result == ["frequency_master", "frequency_long"]


def test_process_choice_export_all():
    tables = ["frequency_master", "frequency_pivoted"]
    export_all_choice = str(len(tables) + 1)
    result = extract.process_choice(export_all_choice, tables)
    assert result == tables


def test_process_choice_exit():
    tables = ["frequency_master", "frequency_pivoted"]
    exit_choice = str(len(tables) + 2)
    result = extract.process_choice(exit_choice, tables)
    assert result == []


def test_process_choice_invalid_input():
    tables = ["frequency_master"]
    result = extract.process_choice("abc", tables)
    assert result == []


def test_process_choice_out_of_range_number_ignored():
    tables = ["frequency_master"]
    result = extract.process_choice("5", tables)
    assert result == []
    