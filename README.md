# Official SDDS Python Module

This is the official Python interface to the [SDDS toolkit](https://github.com/rtsoliday/SDDS)
developed at Argonne National Laboratory. It reads and writes **Self Describing
Data Sets (SDDS)** files using the native SDDS library.

Install **`soliday.sdds`** from PyPI and use **`import sdds`** in Python.
The [PyLHC project](https://github.com/pylhc/sdds) publishes a separate distribution
named `sdds` on PyPI. Both distributions use the same import name, so install them
in separate environments.

## Features

- **Read and Write** SDDS files in ASCII and binary formats.
- Support for parameters, arrays, and columns, including SDDS6 enums.
- Define and manipulate data with ease.
- Multi-page data handling for advanced use cases.
- The `read()` and `write()` functions offer an interface similar to PyLHC's, with support for multiple pages and column data.

## Requirements

- Use standard CPython with the GIL enabled. The Windows x64 package supports 3.8 through 3.15. Linux and macOS packages are built separately for each CPython minor version starting at 3.8.
- Version 6.0.0 requires the SDDS 6 native library. Rebuild the extension and library together when upgrading from 5.x. The Windows package includes the SDDS DLLs and the OpenMP runtime.

## Installation

Choose one installation method. For PyPI, run

```bash
python -m pip install soliday.sdds
```

For Conda, run

```bash
conda install soliday::sdds
```

## Usage

### SDDS6 enums

Each enum field has its own dictionary of signed 32-bit codes and unique UTF-8 labels.
Pass a Python dictionary or an SDDS mapping string such as `"0:OFF,10:ON,-1:FAULT"`
as `enum_values`. Use integer codes or exact labels for data and a decimal code for
a fixed parameter. The reader returns integer codes.

```python
import sdds

states = {0: "OFF", 10: "ON", -1: "FAULT"}
data = sdds.SDDS()
data.mode = sdds.SDDS_BINARY
data.defineParameter("target", type=sdds.SDDS_ENUM, fixedValue=10, enum_values=states)
data.defineSimpleParameter("mode", sdds.SDDS_ENUM, "0:Manual,1:Auto")
data.defineSimpleArray("channels", sdds.SDDS_ENUM, 1, enum_values=states)
data.defineSimpleColumn("state", sdds.SDDS_ENUM, enum_values=states)
data.setParameterValue("mode", "Auto")
data.setArrayValueList("channels", ["ON", 0], [2])
data.setColumnValueList("state", [10, "FAULT", 0])
data.save("states.sdds")

result = sdds.load("states.sdds")
labels = result.getColumnEnumValues("state")
print([labels[code] for code in result.getColumnValueList("state")])
# ['ON', 'FAULT', 'OFF']

structured = sdds.read("states.sdds")
assert sdds.parse_enum_values(structured.definitions["channels"].enum_values) == states
sdds.write(structured, "copy.sdds")
```

`getParameterEnumValues`, `getArrayEnumValues`, and `getColumnEnumValues` return
a dictionary for enums and `None` for other types. The low-level `sddsdata.Define*`
functions accept the mapping string as a final argument. The corresponding
`Get*Definition` lists have one extra item at the end for enums only.
Unknown labels, unmapped codes and duplicate labels or codes are errors. Enum
fields do not accept format strings or nonzero field lengths.

A binary layout with no pages loads with `pageCount() == 0`. In ASCII, a
layout with only fixed parameters or no fields represents one page. Use
binary mode to preserve other page counts for these layouts.
A page value supplied for a fixed parameter must agree with the header.
Use `r"\000"` for a fixed empty string. An empty definition string
means the parameter is supplied on each page. Fixed strings use SDDS escapes.
Use `r"\012"` for a newline, `r"\042"` for a double quote and `r"\\"` for a
literal backslash in a fixed string. Fixed strings must decode to valid UTF-8.
An escaped NUL is allowed only as the entire value of an empty fixed string.
Without enums the high-level writer rejects literal newlines and unescaped
double quotes in header metadata before opening the destination. Legacy
readers would replace the newlines with spaces and retain the backslashes
added before quotes. Ordinary page strings do not have this restriction.
Fixed integer values must fit their declared type. For
`SDDS_CHARACTER`, use one character with a code point from 0 through 255.

The writer chooses SDDS6 when the layout contains an enum. For older readers,
convert enums explicitly with `sddscast` or use primitive fields. Files without
enums retain the toolkit's usual minimum format version. The toolkit writes
`.xz` and `.lzma` files in binary mode. Use ASCII for `SDDS_LONGDOUBLE` on
Windows and Apple Silicon, where the native 80-bit binary format is unavailable.
Python returns these values as ordinary double-precision floats. Reading a
finite nonzero value that would become infinity or zero during ASCII parsing
or conversion to a Python float raises `OverflowError`. Explicit infinities,
NaNs and representable subnormal values are supported. The writer also
rejects fixed long doubles outside the Python float range and finite nonzero
values that would round to zero in `SDDS_FLOAT`.

`SDDS.save()` and `write()` write regular files to a temporary location in
the destination directory and check that the closed file's header can be
read before replacing the file. Without enums, long definitions can exceed
the legacy header limit. In this case saving raises a ValueError and preserves
the original. A failed load also leaves the previous dataset unchanged.
This requires write access to that directory. Saving through a symbolic link
updates its target. Hard links to the old file retain the old contents.
Pipes and devices are written directly.

`loadSparse(path, interval, offset)` samples rows in **each** page starting at
the zero-based offset. `loadLastRows(path, count)` returns up to `count`
complete rows from the end of each page. This also works for uncounted ASCII
pages and for fixed-row pages that end cleanly before their declared count.
An XZ decoder error raises `ValueError` even when fixed-row recovery is enabled.
Use `load` when different field kinds share a name, since `read` uses
a single dictionary keyed by name.

### Creating an SDDS File

Below is an example of how to create an SDDS file with parameters, columns, and arrays.

```python
import sdds

def main():
    # Initialize the SDDS object
    sdds_obj = sdds.SDDS()
    
    # Specify the name of the output SDDS file
    output_file = "output_all_data_types.sdds"
    
    # Set the description of the SDDS file with a brief text and detailed contents
    sdds_obj.setDescription(
        "Example output file for demonstration purposes",
        "Includes parameters, columns, and arrays with primitive types."
    )
    
    # Define parameters
    sdds_obj.defineSimpleParameter("param_short",  sdds.SDDS_SHORT)
    sdds_obj.defineSimpleParameter("param_ushort", sdds.SDDS_USHORT)
    sdds_obj.defineSimpleParameter("param_long", sdds.SDDS_LONG)
    sdds_obj.defineSimpleParameter("param_ulong", sdds.SDDS_ULONG)
    sdds_obj.defineSimpleParameter("param_long64", sdds.SDDS_LONG64)
    sdds_obj.defineSimpleParameter("param_ulong64", sdds.SDDS_ULONG64)
    sdds_obj.defineSimpleParameter("param_float", sdds.SDDS_FLOAT)
    sdds_obj.defineSimpleParameter("param_double", sdds.SDDS_DOUBLE)
    sdds_obj.defineSimpleParameter("param_string", sdds.SDDS_STRING)
    sdds_obj.defineSimpleParameter("param_character", sdds.SDDS_CHARACTER)
    
    # Define columns
    sdds_obj.defineSimpleColumn("col_short", sdds.SDDS_SHORT)
    sdds_obj.defineSimpleColumn("col_ushort", sdds.SDDS_USHORT)
    sdds_obj.defineSimpleColumn("col_long", sdds.SDDS_LONG)
    sdds_obj.defineSimpleColumn("col_ulong", sdds.SDDS_ULONG)
    sdds_obj.defineSimpleColumn("col_long64", sdds.SDDS_LONG64)
    sdds_obj.defineSimpleColumn("col_ulong64", sdds.SDDS_ULONG64)
    sdds_obj.defineSimpleColumn("col_float", sdds.SDDS_FLOAT)
    sdds_obj.defineSimpleColumn("col_double", sdds.SDDS_DOUBLE)
    sdds_obj.defineSimpleColumn("col_string", sdds.SDDS_STRING)
    sdds_obj.defineSimpleColumn("col_character", sdds.SDDS_CHARACTER)
    
    # Define arrays
    # The third parameter specifies the dimensionality of the array
    sdds_obj.defineSimpleArray("array_short", sdds.SDDS_SHORT, 1)
    sdds_obj.defineSimpleArray("array_ushort", sdds.SDDS_USHORT, 1)
    sdds_obj.defineSimpleArray("array_long", sdds.SDDS_LONG, 2)
    sdds_obj.defineSimpleArray("array_ulong", sdds.SDDS_ULONG, 1)
    sdds_obj.defineSimpleArray("array_long64", sdds.SDDS_LONG64, 1)
    sdds_obj.defineSimpleArray("array_ulong64", sdds.SDDS_ULONG64, 1)
    sdds_obj.defineSimpleArray("array_float", sdds.SDDS_FLOAT, 1)
    sdds_obj.defineSimpleArray("array_double", sdds.SDDS_DOUBLE, 1)
    sdds_obj.defineSimpleArray("array_string", sdds.SDDS_STRING, 1)
    sdds_obj.defineSimpleArray("array_character", sdds.SDDS_CHARACTER, 1)
    
    # -------------------------
    # Populate Page 1 with Data
    # -------------------------
    
    # Set parameter values for Page 1
    sdds_obj.setParameterValue("param_short", 1, page=1)
    sdds_obj.setParameterValue("param_ushort", 2, page=1)
    sdds_obj.setParameterValue("param_long", 3, page=1)
    sdds_obj.setParameterValue("param_ulong", 4, page=1)
    sdds_obj.setParameterValue("param_long64", 5, page=1)
    sdds_obj.setParameterValue("param_ulong64", 6, page=1)
    sdds_obj.setParameterValue("param_float", 7.7, page=1)
    sdds_obj.setParameterValue("param_double", 8.8, page=1)
    sdds_obj.setParameterValue("param_string", "Page 1 String", page=1)
    sdds_obj.setParameterValue("param_character", "A", page=1)
    
    # Define column data for Page 1
    columns_page1 = {
        "col_short": [1, 2],
        "col_ushort": [3, 4],
        "col_long": [5, 6],
        "col_ulong": [7, 8],
        "col_long64": [9, 10],
        "col_ulong64": [11, 12],
        "col_float": [13.1, 14.2],
        "col_double": [15.3, 16.4],
        "col_string": ["String1", "String2"],
        "col_character": ["X", "Y"],
    }
    
    # Populate column data for Page 1
    for col_name, col_data in columns_page1.items():
        sdds_obj.setColumnValueList(col_name, col_data, page=1)
    
    # Define array data for Page 1 (one-dimensional arrays)
    arrays_page1_1d = {
        "array_short": [1, 2, 3],
        "array_ushort": [4, 5, 6],
        "array_ulong": [10, 11, 12],
        "array_long64": [13, 14, 15],
        "array_ulong64": [16, 17, 18],
        "array_float": [19.1, 20.2, 21.3],
        "array_double": [22.4, 23.5, 24.6],
        "array_string": ["Array1", "Array2", "Array3"],
        "array_character": ["M", "N", "O"],
    }
    
    # Populate one-dimensional array data for Page 1
    for array_name, array_data in arrays_page1_1d.items():
        sdds_obj.setArrayValueList(array_name, array_data, [3], page=1)
        
    # Define array data for Page 1 (two-dimensional array)
    arrays_page1_2d = {
        "array_long": [7, 8, 9, 17, 18, 19],
    }
    
    # Populate two-dimensional array data for Page 1
    for array_name, array_data in arrays_page1_2d.items():
        sdds_obj.setArrayValueList(array_name, array_data, [2, 3], page=1)
    
    # -------------------------
    # Populate Page 2 with Data
    # -------------------------
    
    # Set parameter values for Page 2
    sdds_obj.setParameterValue("param_short", 10, page=2)
    sdds_obj.setParameterValue("param_ushort", 20, page=2)
    sdds_obj.setParameterValue("param_long", 30, page=2)
    sdds_obj.setParameterValue("param_ulong", 40, page=2)
    sdds_obj.setParameterValue("param_long64", 50, page=2)
    sdds_obj.setParameterValue("param_ulong64", 60, page=2)
    sdds_obj.setParameterValue("param_float", 70.7, page=2)
    sdds_obj.setParameterValue("param_double", 80.8, page=2)
    sdds_obj.setParameterValue("param_string", "Page 2 String", page=2)
    sdds_obj.setParameterValue("param_character", "B", page=2)
    
    # Define column data for Page 2
    columns_page2 = {
        "col_short": [21, 22],
        "col_ushort": [23, 24],
        "col_long": [25, 26],
        "col_ulong": [27, 28],
        "col_long64": [29, 30],
        "col_ulong64": [31, 32],
        "col_float": [33.1, 34.2],
        "col_double": [35.3, 36.4],
        "col_string": ["String3", "String4"],
        "col_character": ["Z", "W"],
    }
    
    # Populate column data for Page 2
    for col_name, col_data in columns_page2.items():
        sdds_obj.setColumnValueList(col_name, col_data, page=2)
    
    # Define array data for Page 2 (one-dimensional arrays)
    arrays_page2_1d = {
        "array_short": [101, 102, 103],
        "array_ushort": [104, 105, 106],
        "array_ulong": [110, 111, 112],
        "array_long64": [113, 114, 115],
        "array_ulong64": [116, 117, 118],
        "array_float": [119.1, 120.2, 121.3],
        "array_double": [122.4, 123.5, 124.6],
        "array_string": ["Array4", "Array5", "Array6"],
        "array_character": ["P", "Q", "R"],
    }
    
    # Populate one-dimensional array data for Page 2
    for array_name, array_data in arrays_page2_1d.items():
        sdds_obj.setArrayValueList(array_name, array_data, [3], page=2)
    
    # Define array data for Page 2 (two-dimensional array)
    arrays_page2_2d = {
        "array_long": [107, 108, 109, 207, 208, 209],
    }
    
    # Populate two-dimensional array data for Page 2
    for array_name, array_data in arrays_page2_2d.items():
        sdds_obj.setArrayValueList(array_name, array_data, [2, 3], page=2)
    
    # -------------------------
    # Save the SDDS File
    # -------------------------
    
    # Save all the defined data into the specified SDDS file
    sdds_obj.save(output_file)

    # Optionally delete the SDDS object
    del sdds_obj

if __name__ == "__main__":
    main()
```

### Reading an SDDS File

Here’s how to read and inspect an SDDS file:

```python
import sdds

def main():
    # Specify the input SDDS file.
    input_file = "output_all_data_types.sdds"
    
    # Load the SDDS file into the SDDS object
    sdds_obj = sdds.load(input_file)
    
    # Determine and display the file mode: Binary or ASCII
    if sdds_obj.mode == sdds.SDDS_BINARY:
        print("SDDS file mode: SDDS_BINARY")
    else:
        print("SDDS file mode: SDDS_ASCII")
    
    # Display the description text if available
    if sdds_obj.description[0]:
        print(f"SDDS file description text: {sdds_obj.description[0]}")
    
    # Display additional description contents if available
    if sdds_obj.description[1]:
        print(f"SDDS file description contents: {sdds_obj.description[1]}")
    
    # Check and print parameter definitions if any are present
    if sdds_obj.parameterName:
        print("\nParameters:")
        for i, definition in enumerate(sdds_obj.parameterDefinition):
            name = sdds_obj.parameterName[i]
            datatype = sdds.sdds_data_type_to_string(definition[4])
            units = definition[1]
            description = definition[2]
            print(f"  {name}")
            print(f"    Datatype: {datatype}", end="")
            if units:
                print(f", Units: {units}", end="")
            if description:
                print(f", Description: {description}", end="")
            print("")  # Newline for readability
    
    # Check and print array definitions if any are present
    if sdds_obj.arrayName:
        print("\nArrays:")
        for i, definition in enumerate(sdds_obj.arrayDefinition):
            name = sdds_obj.arrayName[i]
            datatype = sdds.sdds_data_type_to_string(definition[5])
            units = definition[1]
            description = definition[2]
            dimensions = definition[7]
            print(f"  {name}")
            print(f"    Datatype: {datatype}, Dimensions: {dimensions}", end="")
            if units:
                print(f", Units: {units}", end="")
            if description:
                print(f", Description: {description}", end="")
            print("")  # Newline for readability
    
    # Check and print column definitions if any are present
    if sdds_obj.columnName:
        print("\nColumns:")
        for i, definition in enumerate(sdds_obj.columnDefinition):
            name = sdds_obj.columnName[i]
            datatype = sdds.sdds_data_type_to_string(definition[4])
            units = definition[1]
            description = definition[2]
            print(f"  {name}")
            print(f"    Datatype: {datatype}", end="")
            if units:
                print(f", Units: {units}", end="")
            if description:
                print(f", Description: {description}", end="")
            print("")  # Newline for readability
    
    # Iterate through each loaded page and display parameter, array, and column data
    for page in range(sdds_obj.loaded_pages):
        print(f"\nPage: {page + 1}")
        
        # Display parameter data for the current page
        for i, name in enumerate(sdds_obj.parameterName):
            value = sdds_obj.parameterData[i][page]
            print(f"  Parameter '{name}': {value}")
        
        # Display array data for the current page
        for i, name in enumerate(sdds_obj.arrayName):
            value = sdds_obj.arrayData[i][page]
            print(f"  Array '{name}': {value}")
        
        # Display column data for the current page
        for i, name in enumerate(sdds_obj.columnName):
            value = sdds_obj.columnData[i][page]
            print(f"  Column '{name}': {value}")

    # Optionally delete the SDDS object
    del sdds_obj

if __name__ == "__main__":
    main()
```

## Building and testing

Place the [SDDS toolkit](https://github.com/rtsoliday/SDDS) alongside this checkout.
Rebuild the toolkit and extension together to include the ASCII quoted-string
and long-double range fixes.
On Windows, also provide the sibling GSL checkout, MSVC x64 tools, Cygwin, GNU Make
and the CPython installations under `C:\Python38` through `C:\Python315`.
Run `make sdds` to build the native libraries and extensions. On Linux and
macOS, select the interpreter explicitly, for example with
`make PYTHON=/path/to/python3.12 sdds`. Repeat for each desired Python version.

### PyPI wheels

Run `python PyPI/build.py` with the interpreter selected for the native build
on Unix. The separate `PYPI_PYTHON` environment variable can point to a
newer interpreter with the packaging tools installed. Use a recent Python
environment with `build` and `wheel`. For `--no-isolation`, also install
`setuptools>=77`.

- Linux requires `patchelf` on PATH and `auditwheel>=6.8.2` in the packaging
  environment. The build bundles runtime dependencies and determines the
  manylinux tag from the binaries. To support an older glibc, rebuild the
  toolkit and extension on a compatible system.
- macOS requires the Xcode command-line tools and `delocate>=0.13` in the
  packaging environment to bundle libraries and check the architecture.
- Windows builds eight wheels, one for each standard CPython ABI from 3.8
  through 3.15. Build from a Visual Studio x64 developer prompt so the OpenMP
  runtime is available. Each wheel contains its matching extension and DLLs.

### Conda packages

Use `python Anaconda/build.py` to stage the recipe. The recipe includes GSL,
xz and zlib when the packaged binaries link to those external libraries.
On Windows, use conda-build 26.9 or newer for CPython 3.15 so the build tool
uses the site-packages location recorded by the Python package.
On macOS, the highest deployment target among the extension and bundled
libraries sets the minimum macOS version. On Linux, provide `readelf`
(binutils) and `patchelf` on PATH. For shared GSL, build against the version
available in the Conda host so that the required library names match.
For example, in a Linux Conda environment containing Python and GSL, run

```bash
make sdds PYTHON="$CONDA_PREFIX/bin/python" \
    GSL_LIB="$CONDA_PREFIX/lib/libgsl.so" \
    GSLCBLAS_LIB="$CONDA_PREFIX/lib/libgslcblas.so"
python Anaconda/build.py
(cd Anaconda && conda-build src --package-format=.conda)
```

### Release checks

Use a clean checkout on each release VM. Test the newly built wheel under
`PyPI/src/dist` in a fresh environment for each supported Python version.
Run the following from the checkout root with `WHEEL` set to that file.
Run the first two checks in the packaging environment.

```bash
python -m twine check --strict "$WHEEL"
python -m auditwheel show "$WHEEL"  # Linux only
# In the clean test environment for the target Python
python -m pip install --no-index "$WHEEL"
python -m unittest discover -s tests -v
```

Run the same tests with the built Conda package installed in a separate
environment. Check that the SDDS6 fixture test ran without skipping. The
tests use the sibling toolkit's fixtures by default. Set `SDDS_ROOT` to
use another toolkit checkout.

## Documentation

See [Usage](#usage) for Python examples and API details. The [SDDS Toolkit C library reference](https://ops.aps.anl.gov/manuals/SDDSlib/html/files.html) documents the native library.

## License

This project is licensed under the **SDDS Toolkit License**. See the [LICENSE](https://ops.aps.anl.gov/manuals/SDDSlib/html/LICENSE_source.html) file for details.

## Contact

For questions or support, email [soliday@anl.gov](mailto:soliday@anl.gov)
