"""
@file sdds.py
@brief Python script providing the SDDS Python module.
@details
This module provides the `SDDS` class and associated methods to load, manipulate, and save SDDS files.
It supports both ASCII and binary SDDS formats and provides functionality to read, write, and manipulate SDDS data.

Dependencies:
    sddsdata module
"""

import importlib
import importlib.util
import os
import re
import stat
import sys
import sysconfig
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from math import prod
from operator import index
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Mapping, Optional, Union


def _load_sddsdata_module():
    name = f"{__package__}.sddsdata" if __package__ else "sddsdata"
    if sys.implementation.name != "cpython" or sysconfig.get_config_var("Py_GIL_DISABLED"):
        raise ImportError("The SDDS extension requires standard CPython with the GIL.")
    if sys.platform == "win32":
        package_dir = Path(__file__).resolve().parent
        if any(package_dir.glob("sddsdata[0-9]*.pyd")):
            # The files are ABI-specific, but all export PyInit_sddsdata.
            binary = package_dir / f"sddsdata{sys.version_info.minor}.pyd"
            if not binary.is_file():
                raise ImportError(f"No SDDS extension for Python {sys.version_info.major}.{sys.version_info.minor} ({binary.name}).")
            spec = importlib.util.spec_from_file_location(name, binary)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            sys.modules[name] = module
            return module
    return importlib.import_module(name)


if sys.platform == "win32":
    # Keep the directory registered for the lifetime of the extension.
    _dll_directory = os.add_dll_directory(str(Path(__file__).resolve().parent))

sddsdata = _load_sddsdata_module()
if not hasattr(sddsdata, "IsDatasetOpen") or not hasattr(sddsdata, "ParseEnumValues"):
    raise ImportError("Rebuild the sddsdata extension with the SDDS 6 headers and libraries.")


def parse_enum_values(enum_values):
    """Return the ordered code-to-label dictionary for an SDDS enum_values string."""
    return sddsdata.ParseEnumValues(enum_values)


_label_escapes = str.maketrans({
    "\\": r"\\", ",": r"\,", ":": r"\:", '"': r'\"',
    "\n": r"\n", "\r": r"\r", "\t": r"\t",
})


def _enum_metadata(datatype, enum_values, format_string, field_length=0):
    """Append the logical dictionary only to enum definitions, preserving legacy lists."""
    if datatype != SDDS.SDDS_ENUM:
        if enum_values is not None:
            raise ValueError("Only SDDS_ENUM fields can have enum_values.")
        return []
    if format_string or field_length:
        raise ValueError("SDDS_ENUM fields cannot have a format string or field length.")
    if isinstance(enum_values, Mapping):
        pairs = []
        for code, label in enum_values.items():
            if not isinstance(code, int) or not isinstance(label, str):
                raise TypeError("enum_values must map integer codes to string labels.")
            pairs.append(f"{int(code)}:{label.translate(_label_escapes)}")
        enum_values = ",".join(pairs)
    if not isinstance(enum_values, str) or not enum_values:
        raise ValueError("SDDS_ENUM requires a nonempty enum_values mapping.")
    parse_enum_values(enum_values)
    return [enum_values]


def _validate_fixed_enum(name, definition, values):
    """Fixed parameters skip native per-page conversion and must match the header."""
    code = int(definition[5])
    label = parse_enum_values(definition[-1])[code]
    for value in values:
        if isinstance(value, str):
            valid = value == label
        else:
            actual = index(value)
            if not -(2**31) <= actual < 2**31:
                raise OverflowError(f"Enum code {actual} is out of range for parameter {name!r}.")
            valid = actual == code
        if not valid:
            raise ValueError(f"Invalid fixed enum value {value!r} for {name!r}.")


@contextmanager
def _output_path(output):
    """Publish regular files only after all native writes and close succeed."""
    target = Path(output)
    try:
        existing = os.stat(output)
    except FileNotFoundError:
        existing = None
        # Only the leaf may be missing. Non-strict resolution can silently
        # turn missing/../file into an overwrite of a different file.
        while target.is_symlink():
            link = os.readlink(target)
            # Path normalizes a trailing separator or "/." away, but those
            # targets require a directory and cannot name a new regular file.
            if os.path.basename(link) in ("", "."):
                raise
            target = target.parent / link
        target = target.parent.resolve(strict=True) / target.name
    else:
        if not stat.S_ISREG(existing.st_mode):
            # Pipes and devices must be opened directly.
            yield output
            return
        target = target.resolve(strict=True)

    # Follow symlinks, but retain the requested filename for compression.
    # A private directory lets the native writer create new files with the
    # normal umask, on the same filesystem as the final destination.
    with ExitStack() as stack:
        if existing and hasattr(os, "lockf"):
            # Preserve the toolkit's POSIX write permission and lock checks.
            fd = os.open(target, os.O_WRONLY)
            stack.callback(os.close, fd)
            os.lockf(fd, os.F_TLOCK, 0)
        directory = stack.enter_context(TemporaryDirectory(dir=target.parent, prefix=".sdds-"))
        staged = os.path.join(directory, os.path.basename(output))
        yield staged
        if existing:
            os.chmod(staged, stat.S_IMODE(existing.st_mode))
        os.replace(staged, target)


def _sdds_error(message):
    errors = sddsdata.GetErrorMessages()
    sddsdata.ClearErrors()
    # The toolkit reports scanner failures through its error stack. Match
    # the exception raised by the extension on wider long double platforms.
    details = "".join(errors).strip()
    if any(error.startswith("SDDS_") and error.endswith(" value out of range") for error in errors):
        return OverflowError(f"{message}\n{details}")
    return ValueError(f"{message}\n{details}" if details else message)


class SDDS:
    """
    A class to represent and manipulate SDDS datasets.

    This class provides methods to load, manipulate, and save SDDS data.
    It supports ASCII and binary formats and facilitates operations on parameters, arrays, and columns.

    Attributes:
        index (int): The index of the SDDS dataset (integer from 0 to 1000).
        description (list): List containing the description text and contents of the SDDS file.
        parameterName (list): List of parameter names.
        arrayName (list): List of array names.
        columnName (list): List of column names.
        parameterDefinition (list): List of parameter definitions.
        arrayDefinition (list): List of array definitions.
        arrayDimensions (list): List of array dimensions.
        columnDefinition (list): List of column definitions.
        parameterData (list): List of parameter data values.
        arrayData (list): List of array data values.
        columnData (list): List of column data values.
        mode (int): The data storage mode (`SDDS_ASCII` or `SDDS_BINARY`).
    """

    # Class constants for error printing modes
    SDDS_VERBOSE_PrintErrors = 1     # Verbose error printing mode
    SDDS_EXIT_PrintErrors = 2        # Exit on error printing mode

    # Class constants for SDDS check statuses
    SDDS_CHECK_OKAY = 0              # SDDS check status: okay
    SDDS_CHECK_NONEXISTENT = 1       # SDDS check status: non-existent
    SDDS_CHECK_WRONGTYPE = 2         # SDDS check status: wrong type
    SDDS_CHECK_WRONGUNITS = 3        # SDDS check status: wrong units

    # Class constants for data types
    SDDS_LONGDOUBLE = 1
    SDDS_DOUBLE = 2
    SDDS_REAL64 = 2
    SDDS_FLOAT = 3
    SDDS_REAL32 = 3
    SDDS_LONG64 = 4
    SDDS_INT64 = 4
    SDDS_ULONG64 = 5
    SDDS_UINT64 = 5
    SDDS_LONG = 6
    SDDS_INT32 = 6
    SDDS_ULONG = 7
    SDDS_UINT32 = 7
    SDDS_SHORT = 8
    SDDS_INT16 = 8
    SDDS_USHORT = 9
    SDDS_UINT16 = 9
    SDDS_STRING = 10
    SDDS_CHARACTER = 11
    SDDS_ENUM = 12
    SDDS_NUM_TYPES = 12

    # Class constants for modes
    SDDS_BINARY = 1
    SDDS_ASCII = 2
    SDDS_FLUSH_TABLE = 1

    _used_indices = set()  # Class-level attribute to track used indices
    _max_index = 1000  # Maximum allowable index

    def __init__(self, index=None):
        """
        Initializes a new SDDS object.

        Args:
            index (int, optional): Integer index of the SDDS object. If not provided, an available
                                   index will be automatically assigned. Must be between 0 and 1000.

        Raises:
            ValueError: If no index is provided and all indices are in use.
        """
        if index is None:
            # Automatically assign an unused index
            for i in range(self._max_index + 1):
                if i not in self._used_indices and not sddsdata.IsDatasetOpen(i):
                    self.index = i
                    self._used_indices.add(i)
                    break
            else:
                raise ValueError("All SDDS indices are in use. Cannot create a new SDDS object.")
        elif isinstance(index, int) and 0 <= index <= self._max_index:
            if index in self._used_indices or sddsdata.IsDatasetOpen(index):
                raise ValueError(f"Index {index} is already in use.")
            self.index = index
            self._used_indices.add(index)
        else:
            raise ValueError(f"Index {index} must be between 0 and {self._max_index}.")

        # Initialize data storage variables
        self.description = ["", ""]
        self.parameterName = []
        self.arrayName = []
        self.columnName = []
        self.parameterDefinition = []
        self.arrayDefinition = []
        self.arrayDimensions = []
        self.columnDefinition = []
        self.parameterData = []
        self.arrayData = []
        self.columnData = []
        self.mode = self.SDDS_ASCII
        self.loaded_pages = 0
        self._page_count_hint = None

    def __del__(self):
        """
        Destructor to release the index when the object is deleted.
        """
        if hasattr(self, 'index') and self.index in self._used_indices:
            self._used_indices.remove(self.index)

    @contextmanager
    def _dataset(self, initialize, *args):
        """Close every initialized dataset, including on conversion and page errors."""
        sddsdata.ClearErrors()
        if initialize(self.index, *args) != 1:
            raise _sdds_error(f"Failed to open SDDS file {args[-1]!r}.")
        try:
            yield
        except BaseException:
            sddsdata.Terminate(self.index)
            raise
        else:
            if sddsdata.Terminate(self.index) != 1:
                raise _sdds_error(f"Failed to close SDDS file {args[-1]!r}.")

    def load(self, input):
        """Load all pages from an SDDS file."""
        self._load(input, sddsdata.ReadPage)

    def loadSparse(self, input, interval, offset):
        """Read every interval-th row of each page, starting at zero-based offset."""
        if interval < 1 or offset < 0:
            raise ValueError("interval must be positive and offset must be nonnegative.")
        self._load(input, sddsdata.ReadPageSparse, interval, offset)

    def loadLastRows(self, input, lastrows):
        """Read the requested number of rows from the end of each page."""
        if lastrows < 1:
            raise ValueError("lastrows must be positive.")
        self._load(input, sddsdata.ReadPageLastRows, lastrows)

    def _load(self, input, read_page, *args):
        with self._dataset(sddsdata.InitializeInput, os.fspath(input)):
            mode = sddsdata.GetMode(self.index)
            description = sddsdata.GetDescription(self.index)
            parameter_name = sddsdata.GetParameterNames(self.index)
            array_name = sddsdata.GetArrayNames(self.index)
            column_name = sddsdata.GetColumnNames(self.index)

            parameter_definition = [sddsdata.GetParameterDefinition(self.index, name) for name in parameter_name]
            array_definition = [sddsdata.GetArrayDefinition(self.index, name) for name in array_name]
            column_definition = [sddsdata.GetColumnDefinition(self.index, name) for name in column_name]

            parameter_data = [[] for _ in parameter_name]
            array_data = [[] for _ in array_name]
            array_dimensions = [[] for _ in array_name]
            column_data = [[] for _ in column_name]
            loaded_pages = 0
            while True:
                page = read_page(self.index, *args)
                if page == -1:  # A layout without pages is also a valid dataset.
                    break
                if page <= 0:
                    raise _sdds_error(f"Unable to read SDDS page {loaded_pages + 1}.")
                for i, values in enumerate(parameter_data):
                    values.append(sddsdata.GetParameter(self.index, i))
                for i, values in enumerate(array_data):
                    values.append(sddsdata.GetArray(self.index, i))
                    array_dimensions[i].append(sddsdata.GetArrayDimensions(self.index, i))
                rows = sddsdata.RowCount(self.index)
                for i, values in enumerate(column_data):
                    values.append(sddsdata.GetColumn(self.index, i) if rows else [])
                loaded_pages += 1

        # A failed page conversion or close must not expose a partial dataset.
        self.mode = mode
        self.description = description
        self.parameterName = parameter_name
        self.arrayName = array_name
        self.columnName = column_name
        self.parameterDefinition = parameter_definition
        self.arrayDefinition = array_definition
        self.columnDefinition = column_definition
        self.parameterData = parameter_data
        self.arrayData = array_data
        self.arrayDimensions = array_dimensions
        self.columnData = column_data
        self.loaded_pages = loaded_pages
        self._page_count_hint = loaded_pages

    def _validate_pages(self, output):
        """Check page and row counts before opening the destination file."""
        # The toolkit uses a legacy header unless there is an enum. Its
        # parser folds physical newlines and retains backslashes added by
        # the writer before literal quotes. Both changes survive a header read.
        has_enum = (any(d[4] == self.SDDS_ENUM for d in self.parameterDefinition + self.columnDefinition)
                    or any(d[5] == self.SDDS_ENUM for d in self.arrayDefinition))
        if not has_enum:
            # Fixed characters are escaped by the native binding.
            fields = [self.description, *self.arrayDefinition, *self.columnDefinition]
            fields.extend(d[:5] if d[4] == self.SDDS_CHARACTER else d for d in self.parameterDefinition)
            for field in fields:
                for item in field:
                    if not isinstance(item, str):
                        continue
                    if "\n" in item:
                        raise ValueError(r"Legacy SDDS headers cannot preserve newlines. Use \012 in fixed strings.")
                    if re.search(r'(?<!\\)"', item):
                        raise ValueError(r"Legacy SDDS headers cannot preserve unescaped quotes. Use \042 for a literal quote in fixed strings.")
        page_counts = set()
        for kind, names, definitions, data in (
            ("parameter", self.parameterName, self.parameterDefinition, self.parameterData),
            ("array", self.arrayName, self.arrayDefinition, self.arrayData),
            ("column", self.columnName, self.columnDefinition, self.columnData),
        ):
            if not len(names) == len(definitions) == len(data):
                raise ValueError(f"Unmatched {kind} names, definitions and data.")
            if len(set(names)) != len(names):
                raise ValueError(f"Duplicate {kind} name in SDDS layout.")
            for name, definition, values in zip(names, definitions, data):
                fixed = kind == "parameter" and definition[5] not in ("", None)
                if fixed and not len(values):
                    continue  # The header supplies the value on every page.
                if fixed and definition[4] == self.SDDS_ENUM:
                    _validate_fixed_enum(name, definition, values)
                page_counts.add(len(values))
        if len(self.arrayDimensions) != len(self.arrayName):
            raise ValueError("Unmatched array names and dimensions.")
        page_counts.update(map(len, self.arrayDimensions))
        if len(page_counts) > 1:
            raise ValueError("Unequal number of pages in SDDS data.")
        # In a fieldless or fixed-only layout, the lists can be empty for
        # both a newly defined dataset and a file read with zero pages.
        pages = next(iter(page_counts), self._page_count_hint)
        if pages is None:
            pages = 1 if self.parameterName else 0
        elif pages < 0:
            raise ValueError("The page count cannot be negative.")
        # ASCII has no page delimiter when the header supplies every value.
        # The native writer always uses binary for .xz and .lzma destinations.
        if (pages > 1 and self.mode == self.SDDS_ASCII and not output.endswith((".xz", ".lzma"))
                and not self.columnName and not self.arrayName
                and all(d[5] not in ("", None) for d in self.parameterDefinition)):
            raise ValueError("ASCII cannot distinguish multiple pages with only fixed parameters. Use binary mode.")
        for page in range(pages):
            if len({len(column[page]) for column in self.columnData}) > 1:
                raise ValueError(f"Unequal number of column rows on page {page + 1}.")
            for i, name in enumerate(self.arrayName):
                shape = [index(length) for length in self.arrayDimensions[i][page]]
                if (len(shape) != self.arrayDefinition[i][7] or
                        any(length < 0 or length > 2**31 - 1 for length in shape) or
                        prod(shape) != len(self.arrayData[i][page])):
                    raise ValueError(f"Invalid dimensions for array {name!r} on page {page + 1}.")
        return pages

    def save(self, output):
        """Write the dataset in the selected ASCII or binary mode."""
        output = os.fsdecode(output)
        pages = self._validate_pages(output)
        with _output_path(output) as path:
            self._write_pages(path, pages)
            if path != output:
                # Without enums the toolkit may emit an SDDS1–5 header. A
                # long SDDS6 definition can exceed the legacy reader's limit
                # even when the write and close both succeeded. Read only
                # the staged layout before replacing the destination.
                try:
                    with self._dataset(sddsdata.InitializeInput, path):
                        pass
                except ValueError as exc:
                    raise ValueError(
                        f"Cannot save {output!r}: the output header is unreadable. "
                        "Check for long field descriptions or other unsupported metadata."
                    ) from exc

    def _write_pages(self, output, pages):
        with self._dataset(sddsdata.InitializeOutput, self.mode, 1, *self.description, output):
            for kind, names, definitions, define in (
                ("parameter", self.parameterName, self.parameterDefinition, sddsdata.DefineParameter),
                ("array", self.arrayName, self.arrayDefinition, sddsdata.DefineArray),
                ("column", self.columnName, self.columnDefinition, sddsdata.DefineColumn),
            ):
                for name, definition in zip(names, definitions):
                    if define(self.index, name, *definition) == -1:
                        raise _sdds_error(f"Failed to define {kind} {name!r}.")
            if sddsdata.WriteLayout(self.index) != 1:
                raise _sdds_error("Failed to write SDDS layout.")

            for page in range(pages):
                rows = len(self.columnData[0][page]) if self.columnData else 0
                if sddsdata.StartPage(self.index, rows) != 1:
                    raise _sdds_error("Failed to start SDDS page.")
                for i, values in enumerate(self.parameterData):
                    if not len(values):
                        continue  # A fixed parameter may omit all page values.
                    if sddsdata.SetParameter(self.index, i, values[page]) != 1:
                        raise _sdds_error(f"Failed to set parameter {self.parameterName[i]!r}.")
                for i, values in enumerate(self.arrayData):
                    if sddsdata.SetArray(self.index, i, values[page], self.arrayDimensions[i][page]) != 1:
                        raise _sdds_error(f"Failed to set array {self.arrayName[i]!r}.")
                for i, values in enumerate(self.columnData):
                    if sddsdata.SetColumn(self.index, i, values[page]) != 1:
                        raise _sdds_error(f"Failed to set column {self.columnName[i]!r}.")
                if sddsdata.WritePage(self.index) != 1:
                    raise _sdds_error(f"Failed to write SDDS page {page + 1}.")

    def setDescription(self, text, contents):
        """
        Sets the description for the SDDS object.

        Args:
            text (str): Description text.
            contents (str): Description contents.
        """
        self.description = [text, contents]

    def defineParameter(self, name, symbol="", units="", description="", formatString="", type=SDDS_DOUBLE, fixedValue="", enum_values=None):
        """
        Defines a parameter for the SDDS object.

        Args:
            name (str): Parameter name.
            symbol (str, optional): Parameter symbol.
            units (str, optional): Parameter units.
            description (str, optional): Parameter description.
            formatString (str, optional): Format string for the parameter.
            type (int, optional): Data type of the parameter. Defaults to SDDS_DOUBLE. Valid options include:
                - SDDS_SHORT: 16-bit signed integer.
                - SDDS_USHORT: 16-bit unsigned integer.
                - SDDS_LONG: 32-bit signed integer.
                - SDDS_ULONG: 32-bit unsigned integer.
                - SDDS_LONG64: 64-bit signed integer.
                - SDDS_ULONG64: 64-bit unsigned integer.
                - SDDS_FLOAT: Single-precision floating-point number.
                - SDDS_DOUBLE: Double-precision floating-point number.
                - SDDS_LONGDOUBLE: Long double-precision floating-point number.
                - SDDS_STRING: String (textual data).
                - SDDS_CHARACTER: Single character.
                - SDDS_ENUM: Signed 32-bit code with a label dictionary.
            enum_values: Required for SDDS_ENUM. A code-to-label mapping or SDDS mapping string.
            fixedValue (str, optional): Fixed value of the parameter.

        This method adds a parameter definition to the SDDS object.
        """
        metadata = _enum_metadata(type, enum_values, formatString)
        if type == self.SDDS_ENUM and fixedValue not in ("", None):
            if isinstance(fixedValue, int):
                fixedValue = int(fixedValue)
            elif not isinstance(fixedValue, str) or not re.fullmatch(r"\s*-?[0-9]+\s*", fixedValue, re.ASCII):
                raise ValueError("A fixed enum value must be a decimal code.")
            if int(fixedValue) not in parse_enum_values(metadata[0]):
                raise ValueError(f"Unmapped fixed enum code {fixedValue!r}.")
        self.parameterName.append(name)
        self.parameterDefinition.append(
            [symbol, units, description, formatString, type, fixedValue] + metadata
        )
        self.parameterData.append([])

    def defineSimpleParameter(self, name, type, enum_values=None):
        """
        Defines a simple parameter with minimal information.

        Args:
            name (str): Parameter name.
            type (int): Data type of the parameter. Valid options include:
                - SDDS_SHORT: 16-bit signed integer.
                - SDDS_USHORT: 16-bit unsigned integer.
                - SDDS_LONG: 32-bit signed integer.
                - SDDS_ULONG: 32-bit unsigned integer.
                - SDDS_LONG64: 64-bit signed integer.
                - SDDS_ULONG64: 64-bit unsigned integer.
                - SDDS_FLOAT: Single-precision floating-point number.
                - SDDS_DOUBLE: Double-precision floating-point number.
                - SDDS_LONGDOUBLE: Long double-precision floating-point number.
                - SDDS_STRING: String (textual data).
                - SDDS_CHARACTER: Single character.
                - SDDS_ENUM: Signed 32-bit code with a label dictionary.
            enum_values: Required for SDDS_ENUM. A code-to-label mapping or SDDS mapping string.

        This method adds a parameter definition with default attributes.
        """
        self.defineParameter(name, type=type, enum_values=enum_values)

    def defineArray(self, name, symbol="", units="", description="", formatString="", group_name="", type=SDDS_DOUBLE, fieldLength=0, dimensions=1, enum_values=None):
        """
        Defines an array for the SDDS object.

        Args:
            name (str): Array name.
            symbol (str, optional): Array symbol.
            units (str, optional): Array units.
            description (str, optional): Array description.
            formatString (str, optional): Format string for the array.
            group_name (str, optional): Group name for the array.
            type (int, optional): Data type of the array. Defaults to SDDS_DOUBLE, Valid options include:
                - SDDS_SHORT: 16-bit signed integer.
                - SDDS_USHORT: 16-bit unsigned integer.
                - SDDS_LONG: 32-bit signed integer.
                - SDDS_ULONG: 32-bit unsigned integer.
                - SDDS_LONG64: 64-bit signed integer.
                - SDDS_ULONG64: 64-bit unsigned integer.
                - SDDS_FLOAT: Single-precision floating-point number.
                - SDDS_DOUBLE: Double-precision floating-point number.
                - SDDS_LONGDOUBLE: Long double-precision floating-point number.
                - SDDS_STRING: String (textual data).
                - SDDS_CHARACTER: Single character.
                - SDDS_ENUM: Signed 32-bit code with a label dictionary.
            enum_values: Required for SDDS_ENUM. A code-to-label mapping or SDDS mapping string.
            fieldLength (int, optional): Field length for the array.
            dimensions (int, optional): Number of dimensions of the array. Defaults to 1

        This method adds an array definition to the SDDS object.
        """
        metadata = _enum_metadata(type, enum_values, formatString, fieldLength)
        self.arrayName.append(name)
        self.arrayDefinition.append(
            [symbol, units, description, formatString, group_name, type, fieldLength, dimensions] + metadata
        )
        self.arrayData.append([])
        self.arrayDimensions.append([])

    def defineSimpleArray(self, name, type, dimensions, enum_values=None):
        """
        Defines a simple array with minimal information.

        Args:
            name (str): Array name.
            type (int): Data type of the array. Valid options include:
                - SDDS_SHORT: 16-bit signed integer.
                - SDDS_USHORT: 16-bit unsigned integer.
                - SDDS_LONG: 32-bit signed integer.
                - SDDS_ULONG: 32-bit unsigned integer.
                - SDDS_LONG64: 64-bit signed integer.
                - SDDS_ULONG64: 64-bit unsigned integer.
                - SDDS_FLOAT: Single-precision floating-point number.
                - SDDS_DOUBLE: Double-precision floating-point number.
                - SDDS_LONGDOUBLE: Long double-precision floating-point number.
                - SDDS_STRING: String (textual data).
                - SDDS_CHARACTER: Single character.
                - SDDS_ENUM: Signed 32-bit code with a label dictionary.
            enum_values: Required for SDDS_ENUM. A code-to-label mapping or SDDS mapping string.
            dimensions (int): Number of dimensions of the array.

        This method adds an array definition with default attributes.
        """
        self.defineArray(name, type=type, dimensions=dimensions, enum_values=enum_values)

    def defineColumn(self, name, symbol="", units="", description="", formatString="", type=SDDS_DOUBLE, fieldLength=0, enum_values=None):
        """
        Defines a column for the SDDS object.

        Args:
            name (str): Column name.
            symbol (str, optional): Column symbol.
            units (str, optional): Column units.
            description (str, optional): Column description.
            formatString (str, optional): Format string for the column.
            type (int, optional): Data type of the column. Defaults to SDDS_DOUBLE. Valid options include:
                - SDDS_SHORT: 16-bit signed integer.
                - SDDS_USHORT: 16-bit unsigned integer.
                - SDDS_LONG: 32-bit signed integer.
                - SDDS_ULONG: 32-bit unsigned integer.
                - SDDS_LONG64: 64-bit signed integer.
                - SDDS_ULONG64: 64-bit unsigned integer.
                - SDDS_FLOAT: Single-precision floating-point number.
                - SDDS_DOUBLE: Double-precision floating-point number.
                - SDDS_LONGDOUBLE: Long double-precision floating-point number.
                - SDDS_STRING: String (textual data).
                - SDDS_CHARACTER: Single character.
                - SDDS_ENUM: Signed 32-bit code with a label dictionary.
            enum_values: Required for SDDS_ENUM. A code-to-label mapping or SDDS mapping string.
            fieldLength (int, optional): Field length for the column.

        This method adds a column definition to the SDDS object.
        """
        metadata = _enum_metadata(type, enum_values, formatString, fieldLength)
        self.columnName.append(name)
        self.columnDefinition.append(
            [symbol, units, description, formatString, type, fieldLength] + metadata
        )
        self.columnData.append([])

    def defineSimpleColumn(self, name, type, enum_values=None):
        """
        Defines a simple column with minimal information.

        Args:
            name (str): Column name.
            type (int): Data type of the column. Valid options include:
                - SDDS_SHORT: 16-bit signed integer.
                - SDDS_USHORT: 16-bit unsigned integer.
                - SDDS_LONG: 32-bit signed integer.
                - SDDS_ULONG: 32-bit unsigned integer.
                - SDDS_LONG64: 64-bit signed integer.
                - SDDS_ULONG64: 64-bit unsigned integer.
                - SDDS_FLOAT: Single-precision floating-point number.
                - SDDS_DOUBLE: Double-precision floating-point number.
                - SDDS_LONGDOUBLE: Long double-precision floating-point number.
                - SDDS_STRING: String (textual data).
                - SDDS_CHARACTER: Single character.
                - SDDS_ENUM: Signed 32-bit code with a label dictionary.
            enum_values: Required for SDDS_ENUM. A code-to-label mapping or SDDS mapping string.

        This method adds a column definition with default attributes.
        """
        self.defineColumn(name, type=type, enum_values=enum_values)

    def setParameterValueList(self, name, valueList):
        """
        Sets the list of parameter values for a parameter. This can be used to set values for multiple pages at once.

        Args:
            name (str): Parameter name.
            valueList (list): List of values for the parameter.

        Raises:
            Exception: If the parameter name is invalid.

        This method assigns a list of values to a parameter across pages.
        """
        numberOfParameters = len(self.parameterName)
        if name in self.parameterName:
            self.parameterData[self.parameterName.index(name)] = valueList
        else:
            msg = "Invalid parameter name " + name
            raise Exception(msg)

    def getParameterValueList(self, name):
        """
        Gets the list of parameter values for a parameter. This can be used to get values for multiple pages at once.

        Args:
            name (str): Parameter name.

        Returns:
            list: List of values for the parameter.
            
        Raises:
            Exception: If the parameter name is invalid.

        """
        numberOfParameters = len(self.parameterName)
        if name in self.parameterName:
            return(self.parameterData[self.parameterName.index(name)])
        else:
            msg = "Invalid parameter name " + name
            raise Exception(msg)

    def setParameterValue(self, name, value, page=1):
        """
        Sets a single parameter value at a specific page.

        Args:
            name (str): Parameter name.
            value: Parameter value.
            page (int, optional): Page number (1-based index, defaults to 1).

        Raises:
            Exception: If the parameter name or page is invalid.

        This method sets the parameter value at the specified page.
        """
        page = page - 1
        numberOfParameters = len(self.parameterName)
        if name in self.parameterName:
            i = self.parameterName.index(name)
            if len(self.parameterData[i]) == page:
                self.parameterData[i][page:] = [value]
            elif len(self.parameterData[i]) < page or page < 0:
                msg = "Invalid page " + str(page + 1)
                raise Exception(msg)
            else:
                self.parameterData[i][page] = value
        else:
            msg = "Invalid parameter name " + name
            raise Exception(msg)

    def getParameterValue(self, name, page=1):
        """
        Gets a single parameter value at a specific page.

        Args:
            name (str): Parameter name.
            page (int, optional): Page number (1-based index, defaults to 1).

        Returns:
            value: Parameter value.
            
        Raises:
            Exception: If the parameter name or page is invalid.
        """
        values = self.parameterData[self.parameterName.index(name)]
        if not 1 <= page <= len(values):
            raise ValueError(f"Invalid page {page}")
        return values[page - 1]

    def setArrayValueLists(self, name, valueList, dimensionList):
        """
        Sets the nested list of array values and dimensions for a single array. This can be used to set values for multiple pages at once.

        Args:
            name (str): Array name.
            valueList (list): Nested list of array values.
            dimensionList (list): Nested list of array dimensions.

        Raises:
            Exception: If the array name is invalid.

        This method assigns values and dimensions to an array across pages.
        """
        numberOfArrays = len(self.arrayName)
        if name in self.arrayName:
            i = self.arrayName.index(name)
            self.arrayDimensions[i] = dimensionList
            self.arrayData[i] = valueList
        else:
            msg = "Invalid array name " + name
            raise Exception(msg)

    def getArrayValueLists(self, name):
        """
        Gets the nested list of array values for a single array. This can be used to get values for multiple pages at once.

        Args:
            name (str): Array name.

        Returns:
            list: Nested list of array values.
            
        Raises:
            Exception: If the array name is invalid.
        """
        numberOfArrays = len(self.arrayName)
        if name in self.arrayName:
            return(self.arrayData[self.arrayName.index(name)])
        else:
            msg = "Invalid array name " + name
            raise Exception(msg)

    def getArrayDimensionLists(self, name):
        """
        Gets the nested list of array dimensions for a single array. This can be used to get dimensions for multiple pages at once.

        Args:
            name (str): Array name.

        Returns:
            list: Nested list of array dimensions.
            
        Raises:
            Exception: If the array name is invalid.
        """
        numberOfArrays = len(self.arrayName)
        if name in self.arrayName:
            return(self.arrayDimensions[self.arrayName.index(name)])
        else:
            msg = "Invalid array name " + name
            raise Exception(msg)

    def setArrayValueList(self, name, valueList, dimensionList, page=1):
        """
        Sets a single array value and dimension at a specific page.

        Args:
            name (str): Array name.
            valueList (list): Array values.
            dimensionList (list): Array dimensions.
            page (int, optional): Page number (1-based index, defaults to 1).

        Raises:
            Exception: If the array name or page is invalid.

        This method sets the array values and dimensions at the specified page.
        """
        page = page - 1
        numberOfArrays = len(self.arrayName)
        if name in self.arrayName:
            i = self.arrayName.index(name)
            if len(self.arrayData[i]) == page:
                self.arrayData[i][page:] = [valueList]
                self.arrayDimensions[i][page:] = [dimensionList]
            elif len(self.arrayData[i]) < page or page < 0:
                msg = "Invalid page " + str(page + 1)
                raise Exception(msg)
            else:
                self.arrayData[i][page] = valueList
                self.arrayDimensions[i][page] = dimensionList
        else:
            msg = "Invalid array name " + name
            raise Exception(msg)

    def getArrayValueList(self, name, page=1):
        """
        Gets a single array value at a specific page.

        Args:
            name (str): Array name.
            page (int, optional): Page number (1-based index, defaults to 1).

        Returns:
            list: Array values.
            
        Raises:
            Exception: If the array name or page is invalid.
        """
        values = self.arrayData[self.arrayName.index(name)]
        if not 1 <= page <= len(values):
            raise ValueError(f"Invalid page {page}")
        return values[page - 1]

    def getArrayDimensionList(self, name, page=1):
        """
        Gets a single array dimension at a specific page.

        Args:
            name (str): Array name.
            page (int, optional): Page number (1-based index, defaults to 1).

        Returns:
            list: Array dimension.
            
        Raises:
            Exception: If the array name or page is invalid.
        """
        values = self.arrayDimensions[self.arrayName.index(name)]
        if not 1 <= page <= len(values):
            raise ValueError(f"Invalid page {page}")
        return values[page - 1]

    def setColumnValueLists(self, name, valueList):
        """
        Sets the nested list of column values for a single column. This can be used to set values for multiple pages at once.

        Args:
            name (str): Column name.
            valueList (list): Nested list of column values.

        Raises:
            Exception: If the column name is invalid.

        This method assigns a list of values to a column across pages.
        """
        numberOfColumns = len(self.columnName)
        if name in self.columnName:
            self.columnData[self.columnName.index(name)] = valueList
        else:
            msg = "Invalid column name " + name
            raise Exception(msg)

    def getColumnValueLists(self, name):
        """
        Gets the nested list of column values for a single column. This can be used to get values for multiple pages at once.

        Args:
            name (str): Column name.

        Returns:
            list: Nested list of column values.

        Raises:
            Exception: If the column name is invalid.
        """
        numberOfColumns = len(self.columnName)
        if name in self.columnName:
            return(self.columnData[self.columnName.index(name)])
        else:
            msg = "Invalid column name " + name
            raise Exception(msg)

    def setColumnValueList(self, name, valueList, page=1):
        """
        Sets a single column value list at a specific page.

        Args:
            name (str): Column name.
            valueList (list): Column values.
            page (int, optional): Page number (1-based index, defaults to 1).

        Raises:
            Exception: If the column name or page is invalid.

        This method sets the column values at the specified page.
        """
        page = page - 1
        if name in self.columnName:
            i = self.columnName.index(name)
            if len(self.columnData[i]) == page:
                self.columnData[i][page:] = [valueList]
            elif len(self.columnData[i]) < page or page < 0:
                msg = "Invalid page " + str(page + 1)
                raise Exception(msg)
            else:
                self.columnData[i][page] = valueList
        else:
            msg = "Invalid column name " + name
            raise Exception(msg)

    def getColumnValueList(self, name, page=1):
        """
        Gets a single column value list at a specific page.

        Args:
            name (str): Column name.
            page (int, optional): Page number (1-based index, defaults to 1).

        Returns:
            list: Column values.
            
        Raises:
            Exception: If the column name or page is invalid.
        """
        values = self.columnData[self.columnName.index(name)]
        if not 1 <= page <= len(values):
            raise ValueError(f"Invalid page {page}")
        return values[page - 1]

    def setColumnValue(self, name, value, page=1, row=1):
        """
        Sets a single column value at a specific page and row.

        Args:
            name (str): Column name.
            value: Column value.
            page (int, optional): Page number (1-based index, defaults to 1).
            row (int, optional): Row number (1-based index, defaults to 1).

        Raises:
            Exception: If the column name, page, or row is invalid.

        This method sets the column value at the specified page and row.
        """
        page = page - 1
        row = row - 1
        numberOfColumns = len(self.columnName)
        if name in self.columnName:
            i = self.columnName.index(name)
            if len(self.columnData[i]) == page:
                if row == 0:
                    self.columnData[i][page:] = [[value]]
                else:
                    msg = "Invalid row " + str(row + 1)
                    raise Exception(msg)
            elif len(self.columnData[i]) < page or page < 0:
                msg = "Invalid page " + str(page + 1)
                raise Exception(msg)
            else:
                if len(self.columnData[i][page]) == row:
                    self.columnData[i][page][row:] = [value]
                elif len(self.columnData[i][page]) < row or row < 0:
                    msg = "Invalid row " + str(row + 1)
                    raise Exception(msg)
                else:
                    self.columnData[i][page][row] = value
        else:
            msg = "Invalid column name " + name
            raise Exception(msg)

    def getColumnValue(self, name, page=1, row=1):
        """
        Gets a single column value at a specific page and row.

        Args:
            name (str): Column name.
            page (int, optional): Page number (1-based index, defaults to 1).
            row (int, optional): Row number (1-based index, defaults to 1).

        Returns:
            value: Column value.
            
        Raises:
            Exception: If the column name, page, or row is invalid.
        """
        values = self.columnData[self.columnName.index(name)]
        if not 1 <= page <= len(values):
            raise ValueError(f"Invalid page {page}")
        if not 1 <= row <= len(values[page - 1]):
            raise ValueError(f"Invalid row {row}")
        return values[page - 1][row - 1]

    def getParameterCount(self):
        """
        Retrieves the number of parameters.

        Returns:
            int: The number of parameters.
        """
        return(len(self.parameterName))

    def getArrayCount(self):
        """
        Retrieves the number of arrays.

        Returns:
            int: The number of arrays.
        """
        return(len(self.arrayName))

    def getColumnCount(self):
        """
        Retrieves the number of columns.

        Returns:
            int: The number of columns.
        """
        return(len(self.columnName))

    def getParameterNames(self):
        """
        Retrieves a list of all parameter names.

        Returns:
            list: A list of parameter names as strings, or an empty list.
        """
        return(self.parameterName)

    def getArrayNames(self):
        """
        Retrieves a list of all array names.

        Returns:
            list: A list of array names as strings, or an empty list.
        """
        return(self.arrayName)

    def getColumnNames(self):
        """
        Retrieves a list of all column names.

        Returns:
            list: A list of column names as strings, or an empty list.
        """
        return(self.columnName)

    def getParameterDatatype(self, name):
        """
        Retrieves the data type of a parameter.

        Args:
            name (str): Parameter name.
        
        Returns:
            int: Number representing the data type of the parameter.
        """
        if name in self.parameterName:
            return(self.parameterDefinition[self.parameterName.index(name)][4])
        else:
            msg = "Invalid parameter name " + name
            raise Exception(msg)

    def getArrayDatatype(self, name):
        """
        Retrieves the data type of a array.

        Args:
            name (str): Array name.
        
        Returns:
            int: Number representing the data type of the array.
        """
        if name in self.arrayName:
            return(self.arrayDefinition[self.arrayName.index(name)][5])
        else:
            msg = "Invalid array name " + name
            raise Exception(msg)
    
    def getColumnDatatype(self, name):
        """
        Retrieves the data type of a column.

        Args:
            name (str): Column name.
        
        Returns:
            int: Number representing the data type of the column.
        """
        if name in self.columnName:
            return(self.columnDefinition[self.columnName.index(name)][4])
        else:
            msg = "Invalid column name " + name
            raise Exception(msg)

    def getParameterUnits(self, name):
        """
        Retrieves the units of a parameter.

        Args:
            name (str): Parameter name.
        
        Returns:
            str: Units of the parameter.
        """
        if name in self.parameterName:
            return(self.parameterDefinition[self.parameterName.index(name)][1])
        else:
            msg = "Invalid parameter name " + name
            raise Exception(msg)

    def getArrayUnits(self, name):
        """
        Retrieves the units of an array.
    
        Args:
            name (str): Array name.
        
        Returns:
            str: Units of the array.
        """
        if name in self.arrayName:
            return(self.arrayDefinition[self.arrayName.index(name)][1])
        else:
            msg = "Invalid array name " + name
            raise Exception(msg)
    
    def getColumnUnits(self, name):
        """
        Retrieves the units of a column.

        Args:
            name (str): Column name.
        
        Returns:
            str: Units of the column.
        """
        if name in self.columnName:
            return(self.columnDefinition[self.columnName.index(name)][1])
        else:
            msg = "Invalid column name " + name
            raise Exception(msg)

    def getArrayEnumValues(self, name):
        """Return this array's code-to-label dictionary, or None for a primitive type."""
        definition = self.arrayDefinition[self.arrayName.index(name)]
        return parse_enum_values(definition[-1]) if definition[5] == self.SDDS_ENUM else None

    def getParameterEnumValues(self, name):
        """Return this parameter's code-to-label dictionary, or None for a primitive type."""
        definition = self.parameterDefinition[self.parameterName.index(name)]
        return parse_enum_values(definition[-1]) if definition[4] == self.SDDS_ENUM else None

    def getColumnEnumValues(self, name):
        """Return this column's code-to-label dictionary, or None for a primitive type."""
        definition = self.columnDefinition[self.columnName.index(name)]
        return parse_enum_values(definition[-1]) if definition[4] == self.SDDS_ENUM else None

    def pageCount(self):
        """
        Retrieves the number of loaded pages

        Returns:
            int: Number of loaded pages
        """
        return(self.loaded_pages)



# Expose constants to the module-level namespace
SDDS_VERBOSE_PrintErrors = SDDS.SDDS_VERBOSE_PrintErrors
SDDS_EXIT_PrintErrors = SDDS.SDDS_EXIT_PrintErrors
SDDS_CHECK_OKAY = SDDS.SDDS_CHECK_OKAY
SDDS_CHECK_NONEXISTENT = SDDS.SDDS_CHECK_NONEXISTENT
SDDS_CHECK_WRONGTYPE = SDDS.SDDS_CHECK_WRONGTYPE
SDDS_CHECK_WRONGUNITS = SDDS.SDDS_CHECK_WRONGUNITS
SDDS_LONGDOUBLE = SDDS.SDDS_LONGDOUBLE
SDDS_DOUBLE = SDDS.SDDS_DOUBLE
SDDS_REAL64 = SDDS.SDDS_REAL64
SDDS_FLOAT = SDDS.SDDS_FLOAT
SDDS_REAL32 = SDDS.SDDS_REAL32
SDDS_LONG64 = SDDS.SDDS_LONG64
SDDS_INT64 = SDDS.SDDS_INT64 
SDDS_ULONG64 = SDDS.SDDS_ULONG64
SDDS_UINT64 = SDDS.SDDS_UINT64
SDDS_LONG = SDDS.SDDS_LONG
SDDS_INT32 = SDDS.SDDS_INT32
SDDS_ULONG = SDDS.SDDS_ULONG
SDDS_UINT32 = SDDS.SDDS_UINT32
SDDS_SHORT = SDDS.SDDS_SHORT
SDDS_INT16 = SDDS.SDDS_INT16
SDDS_USHORT = SDDS.SDDS_USHORT
SDDS_UINT16 = SDDS.SDDS_UINT16
SDDS_STRING = SDDS.SDDS_STRING
SDDS_CHARACTER = SDDS.SDDS_CHARACTER
SDDS_ENUM = SDDS.SDDS_ENUM
SDDS_NUM_TYPES = SDDS.SDDS_NUM_TYPES
SDDS_BINARY = SDDS.SDDS_BINARY 
SDDS_ASCII = SDDS.SDDS_ASCII
SDDS_FLUSH_TABLE = SDDS.SDDS_FLUSH_TABLE

def load(input_file) -> SDDS:
    """
    Loads an SDDS file into the SDDS object.

    Args:
        input_file (str): The input SDDS filename to load.

    Raises:
        Exception: If unable to read the SDDS data.

    This method reads the SDDS file specified by `input`, and populates the object's data structures
    with the parameters, arrays, columns, and their respective data.
    """

    # Initialize an SDDS object
    sdds_obj = SDDS()

    # Load the file
    sdds_obj.load(input_file)

    return sdds_obj

def loadSparse(input_file, interval, offset) -> SDDS:
    """
    Loads an SDDS file into the SDDS object with sparse data reading.

    Args:
        input_file (str): The input SDDS filename to load.
        interval (int): Interval between rows to read.
        offset (int): Zero-based row offset in each page.

    Raises:
        Exception: If unable to read the SDDS data.

    This method samples rows on every page with the given interval starting at `offset`.
    """
    # Initialize an SDDS object
    sdds_obj = SDDS()

    # Load the file
    try:
        sdds_obj.loadSparse(input_file, interval, offset)
    except OverflowError:
        raise
    except Exception as e:
        raise ValueError(f"Failed to load the SDDS file: {e}") from e

    return sdds_obj

def loadLastRows(input_file, lastrows) -> SDDS:
    """
    Loads an SDDS file into the SDDS object, reading only the last few rows.

    Args:
        input_file (str): The input SDDS filename to load.
        lastrows (int): Number of last rows to read.

    Raises:
        Exception: If unable to read the SDDS data.

    This method reads only the last `lastrows` rows from each page of the SDDS file.
    """
    # Initialize an SDDS object
    sdds_obj = SDDS()

    # Load the file
    try:
        sdds_obj.loadLastRows(input_file, lastrows)
    except OverflowError:
        raise
    except Exception as e:
        raise ValueError(f"Failed to load the SDDS file: {e}") from e

    return sdds_obj

def save(sdds_obj : SDDS, output_file):
    """
    Saves the SDDS object's data to an SDDS file.

    Args:
        output (str): The output SDDS filename to save the data.

    Raises:
        Exception: If unable to write the SDDS data.

    This method writes the data stored in the SDDS object to the specified file, including the
    parameters, arrays, columns, and their data.
    """
    # Save the file
    try:
        sdds_obj.save(output_file)
    except Exception as e:
        raise ValueError(f"Failed to save the SDDS file: {e}") from e

def sdds_data_type_to_string(data_type_code):
    """
    Converts a numeric SDDS data type code to its string representation.
    
    Args:
        data_type_code (int): Numeric code of the SDDS data type.
        
    Returns:
        str: String representation of the SDDS data type.
    """
    # Mapping of SDDS numeric data type codes to string representations
    data_type_map = {
        1: "SDDS_LONGDOUBLE",
        2: "SDDS_DOUBLE",
        3: "SDDS_FLOAT",
        4: "SDDS_LONG64",
        5: "SDDS_ULONG64",
        6: "SDDS_LONG",
        7: "SDDS_ULONG",
        8: "SDDS_SHORT",
        9: "SDDS_USHORT",
        10: "SDDS_STRING",
        11: "SDDS_CHARACTER",
        12: "SDDS_ENUM",
    }
    return data_type_map.get(data_type_code, "Unknown Data Type")

def sdds_data_type_to_short_string(data_type_code):
    """
    Converts a numeric SDDS data type code to its short string representation.
    
    Args:
        data_type_code (int): Numeric code of the SDDS data type.
        
    Returns:
        str: String representation of the SDDS data type.
    """
    # Mapping of SDDS numeric data type codes to string representations
    data_type_map = {
        1: "longdouble",
        2: "double",
        3: "float",
        4: "long64",
        5: "ulong64",
        6: "long",
        7: "ulong",
        8: "short",
        9: "ushort",
        10: "string",
        11: "character",
        12: "enum",
    }
    return data_type_map.get(data_type_code, "Unknown Data Type")

def sdds_short_string_to_data_type(data_type_code):
    """
    Converts a numeric SDDS data type code to its short string representation.
    
    Args:
        data_type_code (string): String representation of the SDDS data type.
        
    Returns:
        int: Numeric code of the SDDS data type.
    """
    # Mapping of SDDS numeric data type codes to string representations
    data_type_map = {
        "longdouble": 1,
        "double": 2,
        "float": 3,
        "long64": 4,
        "ulong64": 5,
        "long": 6,
        "ulong": 7,
        "short": 8,
        "ushort": 9,
        "string": 10,
        "character": 11,
        "enum": 12,
    }
    return data_type_map.get(data_type_code, "Unknown Data Type")

def demo1(output):
    """
    Demonstrates how to save a demo SDDS file using the SDDS class.

    Args:
        output (str): The output SDDS filename to save the demo data.

    This function creates an SDDS object, populates it with sample data, and saves it to the specified output file.
    """
    x = SDDS()
    x.description[0] = "text"
    x.description[1] = "contents"
    x.parameterName = ["ShortP", "LongP", "FloatP", "DoubleP", "StringP", "CharacterP"]
    x.parameterData = [[1, 6], [2, 7], [3.3, 8.8], [4.4, 9.8], ["five", "ten"], ["a", "b"]]
    x.parameterDefinition = [
        ["", "", "", "", x.SDDS_SHORT, ""],
        ["", "", "", "", x.SDDS_LONG, ""],
        ["", "", "", "", x.SDDS_FLOAT, ""],
        ["", "", "", "", x.SDDS_DOUBLE, ""],
        ["", "", "", "", x.SDDS_STRING, ""],
        ["", "", "", "", x.SDDS_CHARACTER, ""],
    ]

    x.arrayName = ["ShortA", "LongA", "FloatA", "DoubleA", "StringA", "CharacterA"]
    x.arrayDefinition = [
        ["", "", "", "", "", x.SDDS_SHORT, 0, 1],
        ["", "", "", "", "", x.SDDS_LONG, 0, 1],
        ["", "", "", "", "", x.SDDS_FLOAT, 0, 2],
        ["", "", "", "", "", x.SDDS_DOUBLE, 0, 1],
        ["", "", "", "", "", x.SDDS_STRING, 0, 1],
        ["", "", "", "", "", x.SDDS_CHARACTER, 0, 1],
    ]
    x.arrayDimensions = [
        [[6], [8]],
        [[5], [7]],
        [[2, 3], [2, 4]],
        [[4], [5]],
        [[4], [5]],
        [[4], [5]],
    ]
    x.arrayData = [
        [[1, 2, 3, 4, 5, 6], [1, 2, 3, 4, 5, 6, 7, 8]],
        [[1, 2, 3, 4, 5], [1, 2, 3, 4, 5, 6, 7]],
        [[1, 2, 3, 4, 5, 6], [1, 2, 3, 4, 5, 6, 7, 8]],
        [[1, 2, 3, 4], [1, 2, 3, 4, 5]],
        [["one", "two", "three", "four"], ["five", "six", "seven", "eight", "nine"]],
        [["a", "b", "c", "d"], ["e", "f", "g", "h", "i"]],
    ]

    x.columnName = ["ShortC", "LongC", "FloatC", "DoubleC", "StringC", "CharacterC"]
    x.columnData = [
        [[1, 2, 3], [-1, -2, -3, -4]],
        [[1, 2, 3], [-1, -2, -3, -4]],
        [[1, 2, 3], [-1, -2, -3.6, -4.4]],
        [[1, 2, 3], [-1, -2, -3.6, -4.4]],
        [["row 1", "row 2", "row 3"], ["row 1", "row 2", "row 3", "row 4"]],
        [["x", "y", "z"], ["i", "j", "k", "l"]],
    ]
    x.columnDefinition = [
        ["", "", "", "", x.SDDS_SHORT, 0],
        ["", "", "", "", x.SDDS_LONG, 0],
        ["", "", "", "", x.SDDS_FLOAT, 0],
        ["", "", "", "", x.SDDS_DOUBLE, 0],
        ["", "", "", "", x.SDDS_STRING, 0],
        ["", "", "", "", x.SDDS_CHARACTER, 0],
    ]

    x.save(output)
    del x


def demo2(output):
    """
    Demonstrates how to save a demo SDDS file using the SDDS class with simplified definitions.

    Args:
        output (str): The output SDDS filename to save the demo data.

    This function shows how to use simplified methods to define parameters, arrays, and columns.
    """
    x = SDDS()
    x.setDescription("text", "contents")
    names = ["Short", "Long", "Float", "Double", "String", "Character"]
    types = [x.SDDS_SHORT, x.SDDS_LONG, x.SDDS_FLOAT, x.SDDS_DOUBLE, x.SDDS_STRING, x.SDDS_CHARACTER]
    for i in range(6):
        x.defineSimpleParameter(names[i] + "P", types[i])
        if types[i] == x.SDDS_FLOAT:
            x.defineSimpleArray(names[i] + "A", types[i], 2)
        else:
            x.defineSimpleArray(names[i] + "A", types[i], 1)
        x.defineSimpleColumn(names[i] + "C", types[i])
    parameterData = [[1, 6], [2, 7], [3.3, 8.8], [4.4, 9.8], ["five", "ten"], ["a", "b"]]
    for i in range(6):
        x.setParameterValueList(names[i] + "P", parameterData[i])

    arrayDimensions = [
        [[6], [8]],
        [[5], [7]],
        [[2, 3], [2, 4]],
        [[4], [5]],
        [[4], [5]],
        [[4], [5]],
    ]
    arrayData = [
        [[1, 2, 3, 4, 5, 6], [1, 2, 3, 4, 5, 6, 7, 8]],
        [[1, 2, 3, 4, 5], [1, 2, 3, 4, 5, 6, 7]],
        [[1, 2, 3, 4, 5, 6], [1, 2, 3, 4, 5, 6, 7, 8]],
        [[1, 2, 3, 4], [1, 2, 3, 4, 5]],
        [["one", "two", "three", "four"], ["five", "six", "seven", "eight", "nine"]],
        [["a", "b", "c", "d"], ["e", "f", "g", "h", "i"]],
    ]
    for i in range(6):
        x.setArrayValueLists(names[i] + "A", arrayData[i], arrayDimensions[i])

    columnData = [
        [[1, 2, 3], [-1, -2, -3, -4]],
        [[1, 2, 3], [-1, -2, -3, -4]],
        [[1, 2, 3], [-1, -2, -3.6, -4.4]],
        [[1, 2, 3], [-1, -2, -3.6, -4.4]],
        [["row 1", "row 2", "row 3"], ["row 1", "row 2", "row 3", "row 4"]],
        [["x", "y", "z"], ["i", "j", "k", "l"]],
    ]
    for i in range(6):
        x.setColumnValueLists(names[i] + "C", columnData[i])
    x.save(output)


def demo3(output):
    """
    Demonstrates how to save a demo SDDS file using `sddsdata` commands directly.

    Args:
        output (str): The output SDDS filename to save the demo data.

    This function shows how to use `sddsdata` module functions directly to create and save an SDDS file.
    """
    x = SDDS()

    try:
        # Open SDDS output file
        if sddsdata.InitializeOutput(x.index, x.SDDS_BINARY, 1, "", "", output) != 1:
            raise ValueError("Failed to initialize SDDS output.")
        # Setting column_major to true. Only use this if you are going to write whole columns and not one row at a time.
        sddsdata.SetColumnMajorOrder(x.index)
        # Define parameters
        if sddsdata.DefineSimpleParameter(x.index, "ParameterA", "mm", x.SDDS_DOUBLE) != 1:
            raise ValueError("Failed to define parameter.")
        # Define arrays
        if sddsdata.DefineSimpleArray(x.index, "ArrayA", "DegC", x.SDDS_DOUBLE, 1) != 1:
            raise ValueError("Failed to define array.")
        if sddsdata.DefineSimpleArray(x.index, "ArrayB", "DegC", x.SDDS_DOUBLE, 2) != 1:
            raise ValueError("Failed to define array.")
        # Define columns
        if sddsdata.DefineSimpleColumn(x.index, "ColumnA", "Volts", x.SDDS_DOUBLE) != 1:
            raise ValueError("Failed to define column.")
        if sddsdata.DefineSimpleColumn(x.index, "ColumnB", "Amps", x.SDDS_DOUBLE) != 1:
            raise ValueError("Failed to define column.")
        # Write SDDS header
        if sddsdata.WriteLayout(x.index) != 1:
            raise ValueError("Failed to write SDDS layout.")
        # Start SDDS page. Allocate 100 rows.
        if sddsdata.StartPage(x.index, 100) != 1:
            raise ValueError("Failed to start SDDS page.")
        # Set parameter values
        if sddsdata.SetParameter(x.index, "ParameterA", 1.1) != 1:
            raise ValueError("Failed to set parameter value.")
        # Set array values
        if sddsdata.SetArray(x.index, "ArrayA", [1, 2, 3], [3]) != 1:
            raise ValueError("Failed to set array value.")
        if sddsdata.SetArray(x.index, "ArrayB", [1, 2, 3, 4, 5, 6], [2, 3]) != 1:
            raise ValueError("Failed to set array value.")
        # Set column values
        if sddsdata.SetColumn(x.index, "ColumnA", [1, 2, 3]) != 1:
            raise ValueError("Failed to set column value.")
        if sddsdata.SetColumn(x.index, "ColumnB", [1, 2, 3]) != 1:
            raise ValueError("Failed to set column value.")
        # Write page to disk
        if sddsdata.WritePage(x.index) != 1:
            raise ValueError("Failed to write SDDS page.")
        # Close SDDS output file
        if sddsdata.Terminate(x.index) != 1:
            raise ValueError("Failed to terminate SDDS output.")

    except:
        sddsdata.PrintErrors(x.SDDS_VERBOSE_PrintErrors)
        raise


def demo4(output):
    """
    Demonstrates how to save a demo SDDS file using `sddsdata` commands and writing one row at a time.

    Args:
        output (str): The output SDDS filename to save the demo data.

    This function shows how to write data to an SDDS file one row at a time, useful for logging applications.
    """
    x = SDDS()

    try:
        # Open SDDS output file
        if sddsdata.InitializeOutput(x.index, x.SDDS_BINARY, 1, "", "", output) != 1:
            raise ValueError("Failed to initialize SDDS output.")
        # Turning on fsync mode and fixed rows count mode. These are useful for loggers.
        sddsdata.EnableFSync(x.index)
        sddsdata.SetFixedRowCountMode(x.index)
        # Define parameters
        if sddsdata.DefineSimpleParameter(x.index, "ParameterA", "mm", x.SDDS_DOUBLE) != 1:
            raise ValueError("Failed to define parameter.")
        # Define arrays
        if sddsdata.DefineSimpleArray(x.index, "ArrayA", "DegC", x.SDDS_DOUBLE, 1) != 1:
            raise ValueError("Failed to define array.")
        if sddsdata.DefineSimpleArray(x.index, "ArrayB", "DegC", x.SDDS_DOUBLE, 2) != 1:
            raise ValueError("Failed to define array.")
        # Define columns
        if sddsdata.DefineSimpleColumn(x.index, "ColumnA", "Volts", x.SDDS_DOUBLE) != 1:
            raise ValueError("Failed to define column.")
        if sddsdata.DefineSimpleColumn(x.index, "ColumnB", "Amps", x.SDDS_DOUBLE) != 1:
            raise ValueError("Failed to define column.")
        # Write SDDS header
        if sddsdata.WriteLayout(x.index) != 1:
            raise ValueError("Failed to write SDDS layout.")
        # Start SDDS page, allocate 2 rows.
        if sddsdata.StartPage(x.index, 2) != 1:
            raise ValueError("Failed to start SDDS page.")
        # Set parameter values
        if sddsdata.SetParameter(x.index, "ParameterA", 1.1) != 1:
            raise ValueError("Failed to set parameter value.")
        # Set array values
        if sddsdata.SetArray(x.index, "ArrayA", [1, 2, 3], [3]) != 1:
            raise ValueError("Failed to set array value.")
        if sddsdata.SetArray(x.index, "ArrayB", [1, 2, 3, 4, 5, 6], [2, 3]) != 1:
            raise ValueError("Failed to set array value.")
        # Set all columns, one row at a time
        if sddsdata.SetRowValues(x.index, 0, ["ColumnA", 1, "ColumnB", 1]) != 1:
            raise ValueError("Failed to set row values.")
        if sddsdata.SetRowValues(x.index, 1, ["ColumnA", 2, "ColumnB", 2]) != 1:
            raise ValueError("Failed to set row values.")
        # Update page because we reached the row allocation limit set in the StartPage command
        if sddsdata.UpdatePage(x.index, x.SDDS_FLUSH_TABLE) != 1:
            raise ValueError("Failed to update SDDS page.")
        # Set more rows
        if sddsdata.SetRowValues(x.index, 2, ["ColumnA", 3, "ColumnB", 3]) != 1:
            raise ValueError("Failed to set row values.")
        # Update page
        if sddsdata.UpdatePage(x.index, x.SDDS_FLUSH_TABLE) != 1:
            raise ValueError("Failed to update SDDS page.")
        # Close SDDS output file
        if sddsdata.Terminate(x.index) != 1:
            raise ValueError("Failed to terminate SDDS output.")

    except:
        sddsdata.PrintErrors(x.SDDS_VERBOSE_PrintErrors)
        raise


def demo5(output):
    """
    Demonstrates how to open an existing SDDS file and add rows to the last page without loading the whole file into memory.

    Args:
        output (str): The output SDDS filename to append data.

    This function shows how to append data to an existing SDDS file efficiently.
    """
    x = SDDS()

    try:
        # Open SDDS output file
        rows = sddsdata.InitializeAppendToPage(x.index, output, 100)
        if rows == 0:
            raise ValueError("Failed to initialize appending to SDDS page.")
        # Set all columns, one row at a time
        if sddsdata.SetRowValues(x.index, rows, ["ColumnA", 4, "ColumnB", 4]) != 1:
            raise ValueError("Failed to set row values.")
        if sddsdata.SetRowValues(x.index, rows + 1, ["ColumnA", 5, "ColumnB", 5]) != 1:
            raise ValueError("Failed to set row values.")
        if sddsdata.SetRowValues(x.index, rows + 2, ["ColumnA", 6, "ColumnB", 6]) != 1:
            raise ValueError("Failed to set row values.")
        # Update page
        if sddsdata.UpdatePage(x.index, x.SDDS_FLUSH_TABLE) != 1:
            raise ValueError("Failed to update SDDS page.")
        # Close SDDS output file
        if sddsdata.Terminate(x.index) != 1:
            raise ValueError("Failed to terminate SDDS output.")

    except:
        sddsdata.PrintErrors(x.SDDS_VERBOSE_PrintErrors)
        raise


def demo6(output):
    """
    Demonstrates how to open an existing SDDS file and add a new page.

    Args:
        output (str): The output SDDS filename to append data.

    This function shows how to append a new page to an existing SDDS file.
    """
    x = SDDS()

    try:
        # Open SDDS output file
        if sddsdata.InitializeAppend(x.index, output) != 1:
            raise ValueError("Failed to initialize appending to SDDS file.")
        # Allocate rows
        if sddsdata.StartPage(x.index, 100) != 1:
            raise ValueError("Failed to start SDDS page.")
        # Set parameter values
        if sddsdata.SetParameter(x.index, "ParameterA", 1.1) != 1:
            raise ValueError("Failed to set parameter value.")
        # Set array values
        if sddsdata.SetArray(x.index, "ArrayA", [1, 2, 3], [3]) != 1:
            raise ValueError("Failed to set array value.")
        if sddsdata.SetArray(x.index, "ArrayB", [1, 2, 3, 4, 5, 6], [2, 3]) != 1:
            raise ValueError("Failed to set array value.")
        # Set all columns, one row at a time
        if sddsdata.SetRowValues(x.index, 0, ["ColumnA", 7, "ColumnB", 7]) != 1:
            raise ValueError("Failed to set row values.")
        if sddsdata.SetRowValues(x.index, 1, ["ColumnA", 8, "ColumnB", 8]) != 1:
            raise ValueError("Failed to set row values.")
        if sddsdata.SetRowValues(x.index, 2, ["ColumnA", 9, "ColumnB", 9]) != 1:
            raise ValueError("Failed to set row values.")
        # Write page
        if sddsdata.WritePage(x.index) != 1:
            raise ValueError("Failed to write SDDS page.")
        # Close SDDS output file
        if sddsdata.Terminate(x.index) != 1:
            raise ValueError("Failed to terminate SDDS output.")

    except:
        sddsdata.PrintErrors(x.SDDS_VERBOSE_PrintErrors)
        raise

@dataclass
class Description:
    text: Optional[str] = None
    contents: Optional[str] = None


@dataclass
class Parameter:
    name: str
    type: str
    symbol: Optional[Any] = None
    units: Optional[Any] = None
    description: Optional[Any] = None
    format_string: Optional[Any] = None
    fixed_value: Optional[str] = None
    enum_values: Optional[Union[str, Mapping[int, str]]] = None


@dataclass
class Array:
    name: str
    type: str
    symbol: Optional[Any] = None
    units: Optional[Any] = None
    description: Optional[Any] = None
    format_string: Optional[Any] = None
    group_name: Optional[Any] = None
    field_length: Optional[Any] = None
    dimensions: Optional[Any] = None
    enum_values: Optional[Union[str, Mapping[int, str]]] = None


@dataclass
class Column:
    name: str
    type: str
    symbol: Optional[Any] = None
    units: Optional[Any] = None
    description: Optional[Any] = None
    format_string: Optional[Any] = None
    field_length: Optional[Any] = None
    enum_values: Optional[Union[str, Mapping[int, str]]] = None


class SddsFile:
    def __init__(self):
        self.pages = 0
        self.binary = False
        self.definitions = {}
        self.values = {}
        self.array_dims = {}

def read(input_file) -> SddsFile:
    """Read a dataset keyed by field name. Use load() if different kinds share a name."""
    sdds_obj = load(input_file)
    names = sdds_obj.parameterName + sdds_obj.arrayName + sdds_obj.columnName
    if len(names) != len(set(names)):
        raise ValueError("Fields of different kinds share a name. Use sdds.load() to preserve all fields.")

    result = SddsFile()
    result.binary = sdds_obj.mode == SDDS.SDDS_BINARY
    result.description = Description(*(part or None for part in sdds_obj.description))
    result.pages = sdds_obj.loaded_pages

    for cls, field_names, definitions, values in (
        (Parameter, sdds_obj.parameterName, sdds_obj.parameterDefinition, sdds_obj.parameterData),
        (Array, sdds_obj.arrayName, sdds_obj.arrayDefinition, sdds_obj.arrayData),
        (Column, sdds_obj.columnName, sdds_obj.columnDefinition, sdds_obj.columnData),
    ):
        for name, definition, data in zip(field_names, definitions, values):
            symbol, units, description, fmt = definition[:4]
            datatype = definition[5 if cls is Array else 4]
            field = cls(name, sdds_data_type_to_short_string(datatype), symbol or None,
                        units or None, description or None, fmt or None)
            if datatype == SDDS_ENUM:
                field.enum_values = definition[-1]
            if cls is Parameter:
                field.fixed_value = definition[5] or None
            elif cls is Array:
                field.group_name = definition[4] or None
                field.field_length = definition[6] or None
                field.dimensions = definition[7]
            else:
                field.field_length = definition[5] or None
            result.definitions[name] = field
            result.values[name] = data
    result.array_dims = dict(zip(sdds_obj.arrayName, sdds_obj.arrayDimensions))
    return result


def write(sdds_file: SddsFile, output_file):
    """Write the named fields and pages of an SddsFile, preserving enum dictionaries."""
    dataset = SDDS()
    # read() includes an empty value list for every header-only field. A
    # newly constructed fixed-only file may omit the values altogether.
    pages = getattr(sdds_file, "pages", None)
    if pages or sdds_file.values:
        dataset._page_count_hint = pages
    if getattr(sdds_file, "binary", False):
        dataset.mode = SDDS_BINARY
    description = getattr(sdds_file, "description", None)
    if description:
        dataset.setDescription(description.text or "", description.contents or "")

    for name, field in sdds_file.definitions.items():
        if not isinstance(field, (Parameter, Array, Column)):
            raise TypeError(f"Unsupported SDDS definition for {name!r}.")
        datatype = sdds_short_string_to_data_type(field.type)
        if not isinstance(datatype, int):
            raise ValueError(f"Unknown SDDS type {field.type!r} for {name!r}.")
        common = dict(symbol=field.symbol or "", units=field.units or "",
                      description=field.description or "", formatString=field.format_string or "",
                      type=datatype, enum_values=field.enum_values)
        if isinstance(field, Parameter):
            fixed = field.fixed_value if field.fixed_value is not None else ""
            dataset.defineParameter(name, fixedValue=fixed, **common)
            if name in sdds_file.values or fixed == "":
                dataset.setParameterValueList(name, sdds_file.values[name])
        elif isinstance(field, Array):
            dimensions = field.dimensions if field.dimensions is not None else 1
            dataset.defineArray(name, group_name=field.group_name or "", fieldLength=field.field_length or 0,
                                dimensions=dimensions, **common)
            dataset.setArrayValueLists(name, sdds_file.values[name], sdds_file.array_dims[name])
        else:
            dataset.defineColumn(name, fieldLength=field.field_length or 0, **common)
            dataset.setColumnValueLists(name, sdds_file.values[name])

    dataset.save(output_file)
