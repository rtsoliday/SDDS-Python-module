/**
 * @file sddsdatamodule.c
 * @brief Python C extension module (sddsdata) for interfacing with the C language SDDS library.
 * 
 * This file provides a set of Python bindings to the SDDS library for handling
 * scientific data in the Self-Describing Data Sets (SDDS) format.
 */
#include <Python.h>
#include <errno.h>
#include <float.h>
#include <math.h>
#include "SDDS.h"

#ifdef Py_GIL_DISABLED
#error "sddsdata requires a GIL-enabled Python build for the shared SDDS dataset table"
#endif

#if SDDS_VERSION < 6
#error "Rebuild the SDDS library and Python module with SDDS 6 or newer"
#endif

/** 
 * @brief Array of SDDS dataset structures.
 * 
 * This array maintains a collection of SDDS_DATASET structures
 * that correspond to files being managed by the SDDS library.
 */
#define DATASET_COUNT 1001
static SDDS_DATASET dataset_f[DATASET_COUNT];

/* PyArg_ParseTuple's "s" returns UTF-8. Scope the Windows DLL's filename
 * setting to one native call, restoring it before any Python error handling. */
#ifdef _WIN32
#define INITIALIZE_FILE(result, call) do {             \
  int32_t previous = SDDS_SetUTF8Filenames(1);         \
  (result) = (call);                                   \
  SDDS_SetUTF8Filenames(previous);                      \
} while (0)
#else
#define INITIALIZE_FILE(result, call) ((result) = (call))
#endif

/* Use this PyArg_ParseTuple converter before all accesses to the dataset table,
 * including both source and destination for the copy operations. */
static int parse_dataset_index(PyObject *value, void *result)
{
  long index;
  if (!PyIndex_Check(value)) {
    PyErr_SetString(PyExc_TypeError, "Expected an integer SDDS dataset index");
    return 0;
  }
  index = PyLong_AsLong(value);
  if (PyErr_Occurred())
    return 0;
  if (index < 0 || index >= DATASET_COUNT) {
    PyErr_Format(PyExc_IndexError, "SDDS dataset index must be between 0 and %d", DATASET_COUNT - 1);
    return 0;
  }
  *(long *)result = index;
  return 1;
}

/* The unsigned PyArg_ParseTuple formats mask overflowing bits. Toolkit mode
 * flags use all 32 bits, so check their range before narrowing. */
static int parse_uint32(PyObject *value, void *result)
{
  PyObject *integer = PyNumber_Index(value);
  unsigned long long number;
  if (!integer)
    return 0;
  number = PyLong_AsUnsignedLongLong(integer);
  Py_DECREF(integer);
  if (PyErr_Occurred())
    return 0;
  if (number > UINT32_MAX) {
    PyErr_SetString(PyExc_OverflowError, "SDDS mode out of range for uint32_t");
    return 0;
  }
  *(uint32_t *)result = (uint32_t)number;
  return 1;
}

/* Initializers zero the target structure, so reusing an open index would
 * abandon its current stream and buffered writes. SDDS_Terminate clears
 * these fields both on normal close and after failed initialization. */
static int dataset_is_open(const SDDS_DATASET *dataset)
{
  return dataset->mode || dataset->layout.fp || dataset->layout.filename;
}

static PyObject *sddsdata_IsDatasetOpen(PyObject *self, PyObject *args)
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex))
    return NULL;
  return PyBool_FromLong(dataset_is_open(&dataset_f[fileIndex]));
}

static int parse_unused_dataset_index(PyObject *value, void *result)
{
  long index;
  if (!parse_dataset_index(value, result))
    return 0;
  index = *(long *)result;
  if (dataset_is_open(&dataset_f[index])) {
    PyErr_Format(PyExc_RuntimeError, "SDDS dataset %ld is already open. Call Terminate first.", index);
    return 0;
  }
  return 1;
}

static const char *text_or_empty(const char *text)
{
  return text ? text : "";
}

static const char *python_text(PyObject *value)
{
  const char *text;
  Py_ssize_t length;
  if (!PyUnicode_Check(value)) {
    PyErr_SetString(PyExc_TypeError, "Expected an SDDS string");
    return NULL;
  }
  text = PyUnicode_AsUTF8AndSize(value, &length);
  if (text && (Py_ssize_t)strlen(text) != length) {
    PyErr_SetString(PyExc_ValueError, "SDDS strings cannot contain embedded NUL characters");
    return NULL;
  }
  return text;
}

/* Use the toolkit grammar to handle escapes and preserve declaration order.
 * SDDS_EnumEntry returns labels borrowed for the dictionary lifetime. */
static PyObject* sddsdata_ParseEnumValues(PyObject *self, PyObject *args)
{
  const char *values, *label;
  SDDS_ENUM_DEFINITION *definition;
  int32_t i, code;
  PyObject *result, *key, *value;
  if (!PyArg_ParseTuple(args, "s", &values))
    return NULL;
  definition = SDDS_CreateEnumDefinition(values);
  if (!definition) {
    int32_t count;
    char **messages = SDDS_GetErrorMessages(&count, SDDS_ALL_GetErrorMessages);
    /* SDDS_SetError appends the diagnostic followed by a newline entry. */
    if (messages && count >= 2)
      PyErr_Format(PyExc_ValueError, "Invalid SDDS enum_values mapping (%s)", messages[count - 2]);
    else
      PyErr_SetString(PyExc_ValueError, "Invalid SDDS enum_values mapping");
    SDDS_FreeStringArray(messages, count);
    SDDS_Free(messages);
    return NULL;
  }

  result = PyDict_New();
  for (i = 0; result && i < SDDS_EnumCount(definition); i++) {
    if (!SDDS_EnumEntry(definition, i, &code, &label)) {
      PyErr_SetString(PyExc_RuntimeError, "Unable to retrieve SDDS enum entry");
      Py_CLEAR(result);
      break;
    }
    key = PyLong_FromLong(code);
    value = PyUnicode_FromString(label);
    if (!key || !value || PyDict_SetItem(result, key, value) < 0)
      Py_CLEAR(result);
    Py_XDECREF(key);
    Py_XDECREF(value);
  }
  SDDS_FreeEnumDefinition(definition);
  return result;
}

/* Only enums have an extra trailing field in the definition list. */
static int check_enum_values(long type, const char *values)
{
  if (type == SDDS_ENUM && (!values || !*values)) {
    PyErr_SetString(PyExc_ValueError, "SDDS_ENUM requires a nonempty enum_values mapping");
    return 0;
  }
  if (type != SDDS_ENUM && values && *values) {
    PyErr_SetString(PyExc_ValueError, "enum_values is only valid for SDDS_ENUM");
    return 0;
  }
  return 1;
}

/* On malformed input, layout saving can still be deferred. Termination uses
 * the saved layout to release definitions and close the underlying stream. */
static PyObject *failed_initialization(SDDS_DATASET *dataset)
{
  if (dataset->layout.filename && !dataset->original_layout.filename) {
    SDDS_DeferSavingLayout(dataset, 0);
    SDDS_SaveLayout(dataset);
  }
  SDDS_Terminate(dataset);
  return PyLong_FromLong(0);
}

/**
 * @brief Initializes an SDDS dataset for input from a file.
 * 
 * @param self Unused pointer to the module object.
 * @param args Python tuple containing:
 *  - fileIndex (long): Index of the dataset in the array.
 *  - filename (char*): Name of the input file.
 * 
 * @return PyObject* 
 *  - 1 on success.
 *  - 0 on error.
 */
static PyObject* sddsdata_InitializeInput( PyObject* self, PyObject* args ) 
{
  long fileIndex;
  int32_t result;
  char *filename;
  if (!PyArg_ParseTuple(args, "O&s", parse_unused_dataset_index, &fileIndex, &filename)) {
    return NULL;
  }
  INITIALIZE_FILE(result, SDDS_InitializeInput(&dataset_f[fileIndex], filename));
  if (!result)
    return failed_initialization(&dataset_f[fileIndex]);
  return PyLong_FromLong(1);
}

/**
 * @brief Initializes an SDDS dataset for appending data to a file.
 * 
 * @param self Unused pointer to the module object.
 * @param args Python tuple containing:
 *  - fileIndex (long): Index of the dataset in the array.
 *  - filename (char*): Name of the file to append to.
 * 
 * @return PyObject* 
 *  - 1 on success.
 *  - 0 on error.
 */
static PyObject* sddsdata_InitializeAppend( PyObject* self, PyObject* args )
{
  long fileIndex;
  int32_t result;
  char *filename;
  if (!PyArg_ParseTuple(args, "O&s", parse_unused_dataset_index, &fileIndex, &filename)) {
    return 0;
  }
  INITIALIZE_FILE(result, SDDS_InitializeAppend(&dataset_f[fileIndex], filename));
  if (!result)
    return failed_initialization(&dataset_f[fileIndex]);
  return PyLong_FromLong(1);
}

/**
 * @brief Initializes appending data to an existing SDDS page in a file.
 * 
 * @param self Unused pointer to the module object.
 * @param args Python tuple containing:
 *  - fileIndex (long): Index of the dataset in the array.
 *  - filename (char*): Name of the file to append to.
 *  - updateInterval (long): Interval at which data should be updated.
 * 
 * @return PyObject* 
 *  - Number of rows in the page on success.
 *  - 0 on error.
 */
static PyObject* sddsdata_InitializeAppendToPage( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *filename;
  long long updateInterval;
  long result;
  int64_t rowsPresent;
  if (!PyArg_ParseTuple(args, "O&sL", parse_unused_dataset_index, &fileIndex, &filename, &updateInterval)) {
    return 0;
  }
  INITIALIZE_FILE(result, SDDS_InitializeAppendToPage(&dataset_f[fileIndex], filename, updateInterval, &rowsPresent));
  if (result != 1)
    return failed_initialization(&dataset_f[fileIndex]);
  return PyLong_FromLongLong((long long)rowsPresent);
}

/**
 * @brief Initializes an SDDS dataset for output to a file.
 * 
 * @param self Unused pointer to the module object.
 * @param args Python tuple containing:
 *  - fileIndex (long): Index of the dataset in the array.
 *  - data_mode (long): Data mode (e.g., SDDS_BINARY or SDDS_ASCII).
 *  - lines_per_row (long): Number of lines per row in the output file.
 *  - description (char*): Description of the dataset.
 *  - contents (char*): Contents of the dataset.
 *  - filename (char*): Name of the output file.
 * 
 * @return PyObject* 
 *  - 1 on success.
 *  - 0 on error.
 */
static PyObject* sddsdata_InitializeOutput( PyObject* self, PyObject* args )
{
  long fileIndex;
  int32_t result;
  int data_mode, lines_per_row;
  char *description;
  char *contents;
  char *filename;
  if (!PyArg_ParseTuple(args, "O&iisss", parse_unused_dataset_index, &fileIndex, &data_mode, &lines_per_row, &description, &contents, &filename)) {
    return 0;
  }
  /* Check before opening the destination, as opening it truncates it. */
  if ((data_mode != SDDS_ASCII && data_mode != SDDS_BINARY) ||
      (data_mode == SDDS_ASCII && lines_per_row <= 0)) {
    SDDS_SetError("Invalid SDDS output mode or lines per row");
    return PyLong_FromLong(0);
  }
  /* Save even an empty layout: if the first definition fails, Terminate
   * must still have a filename so that it closes the output stream. */
  INITIALIZE_FILE(result, SDDS_InitializeOutput(&dataset_f[fileIndex], data_mode, lines_per_row,
                                                *description ? description : NULL, *contents ? contents : NULL, filename));
  if (!result || !SDDS_SaveLayout(&dataset_f[fileIndex]))
    return failed_initialization(&dataset_f[fileIndex]);
  return PyLong_FromLong(1);
}

/**
 * @brief Sets the data order for the SDDS dataset to column-major.
 * 
 * @param self Unused pointer to the module object.
 * @param args Python tuple containing:
 *  - fileIndex (long): Index of the dataset in the array.
 * 
 * @return PyObject* 
 *  - Py_None (NULL return value in Python).
 */
static PyObject* sddsdata_SetColumnMajorOrder( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return NULL;
  }
  dataset_f[fileIndex].layout.data_mode.column_major = 1;
  Py_RETURN_NONE;
}

/**
 * @brief Sets the row count mode for an SDDS dataset to fixed row count mode.
 * 
 * @param self Unused pointer to the module object.
 * @param args Python tuple containing:
 *  - fileIndex (long): Index of the dataset in the array.
 * 
 * @return PyObject* 
 *  - Py_None (Python's None).
 */
static PyObject* sddsdata_SetFixedRowCountMode( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return NULL;
  }
  SDDS_SetRowCountMode(&dataset_f[fileIndex], SDDS_FIXEDROWCOUNT);
  Py_RETURN_NONE;
}

/**
 * @brief Sets the data order for the SDDS dataset to row-major.
 * 
 * @param self Unused pointer to the module object.
 * @param args Python tuple containing:
 *  - fileIndex (long): Index of the dataset in the array.
 * 
 * @return PyObject* 
 *  - Py_None (Python's None).
 */
static PyObject* sddsdata_SetRowMajorOrder( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return NULL;
  }
  dataset_f[fileIndex].layout.data_mode.column_major = 0;
  Py_RETURN_NONE;
}

/**
 * @brief Enables filesystem synchronization (fsync) for an SDDS dataset.
 * 
 * @param self Unused pointer to the module object.
 * @param args Python tuple containing:
 *  - fileIndex (long): Index of the dataset in the array.
 * 
 * @return PyObject* 
 *  - Py_None (Python's None).
 */
static PyObject* sddsdata_EnableFSync( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return NULL;
  }
  dataset_f[fileIndex].layout.data_mode.fsync_data = 1;
  Py_RETURN_NONE;
}

/**
 * @brief Disables filesystem synchronization (fsync) for an SDDS dataset.
 * 
 * @param self Unused pointer to the module object.
 * @param args Python tuple containing:
 *  - fileIndex (long): Index of the dataset in the array.
 * 
 * @return PyObject* 
 *  - Py_None (Python's None).
 */
static PyObject* sddsdata_DisableFSync( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return NULL;
  }
  dataset_f[fileIndex].layout.data_mode.fsync_data = 0;
  Py_RETURN_NONE;
}

/**
 * @brief Terminates an SDDS dataset, releasing any associated resources.
 * 
 * @param self Unused pointer to the module object.
 * @param args Python tuple containing:
 *  - fileIndex (long): Index of the dataset in the array.
 * 
 * @return PyObject* 
 *  - 1 on success.
 *  - 0 on error.
 */
static PyObject* sddsdata_Terminate( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_Terminate(&dataset_f[fileIndex]));
}

/**
 * @brief Sets the termination mode for SDDS to avoid freeing strings in arrays and tables.
 * 
 * Sets the termination mode to `TERMINATE_DONT_FREE_ARRAY_STRINGS` and 
 * `TERMINATE_DONT_FREE_TABLE_STRINGS`.
 * 
 * @param self Unused pointer to the module object.
 * @param args Unused.
 * 
 * @return PyObject* 
 *  - Py_None (Python's None).
 */
static PyObject* sddsdata_SetTerminateMode( PyObject* self, PyObject* args )
{
  SDDS_SetTerminateMode(TERMINATE_DONT_FREE_TABLE_STRINGS+TERMINATE_DONT_FREE_ARRAY_STRINGS);
  Py_RETURN_NONE;
}

static int check_fixed_number(int32_t type, const char *text);

/* GetParameterDefinition returns the header's escaped spelling. Accept one
 * SDDS escape or one to three octal digits encoding exactly one byte. */
static int valid_character_escape(const char *text)
{
  size_t digits;
  if (text[0] != '\\' || !text[1])
    return 0;
  if (!text[2] && strchr("ntbrfv\\'\"a?!", text[1]))
    return 1;
  digits = strspn(text + 1, "01234567");
  return digits >= 1 && digits <= 3 && !text[digits + 1] && (digits < 3 || text[1] <= '3');
}

/**
 * @brief Defines a parameter in an SDDS dataset.
 * 
 * @param self Unused pointer to the module object.
 * @param args Python tuple containing:
 *  - fileIndex (long): Index of the dataset in the array.
 *  - name (char*): Name of the parameter.
 *  - symbol (char*): Symbol for the parameter (optional).
 *  - units (char*): Units of the parameter (optional).
 *  - description (char*): Description of the parameter (optional).
 *  - format_string (char*): Format string for displaying the parameter (optional).
 *  - type (long): Data type of the parameter (e.g., SDDS_LONG, SDDS_DOUBLE).
 *  - fixed_value (PyObject*): Fixed value for the parameter.
 *  - enum_values (optional): Mapping string, required only for SDDS_ENUM.
 * 
 * @return PyObject* 
 *  - Index of the defined parameter on success.
 *  - -1 on error.
 */
static PyObject* sddsdata_DefineParameter( PyObject* self, PyObject* args )
{
  long fileIndex;
  int type;
  char *name, *symbol, *units, *description, *format_string;
  const char *enum_values = NULL, *fixed = NULL;
  char escaped[5];
  PyObject *fixed_value, *converted = NULL;
  int32_t result;
  if (!PyArg_ParseTuple(args, "O&sssssiO|z", parse_dataset_index, &fileIndex, &name, &symbol, &units, &description, &format_string, &type, &fixed_value, &enum_values))
    return NULL;
  if (!check_enum_values(type, enum_values))
    return NULL;
  if (!*symbol) symbol = NULL;
  if (!*units) units = NULL;
  if (!*description) description = NULL;
  if (!*format_string) format_string = NULL;

  /* Header values are text. Preserve the full integer range instead of
   * formatting all integers as SDDS_LONG, which truncates 64-bit values. */
  if (type == SDDS_CHARACTER && PyUnicode_Check(fixed_value) && PyUnicode_GetLength(fixed_value) == 1) {
    /* Fixed characters are read from a single token, even in binary files.
     * Escape bytes that are not plain ASCII tokens before writing the header. */
    Py_UCS4 c = PyUnicode_ReadChar(fixed_value, 0);
    if (c > 255)
      return PyErr_Format(PyExc_ValueError, "SDDS character requires a single byte-sized character");
    if (c <= 32 || c >= 127 || c == '"' || c == '\\') {
      snprintf(escaped, sizeof(escaped), "\\%03o", (unsigned int)c);
      fixed = escaped;
    } else {
      fixed = python_text(fixed_value);
      if (!fixed)
        return NULL;
    }
  } else if (fixed_value != Py_None) {
    if (!PyUnicode_Check(fixed_value)) {
      if (PyIndex_Check(fixed_value)) {
        /* Normalize bool and IntEnum before formatting on Python 3.8/3.9. */
        PyObject *integer = PyNumber_Long(fixed_value);
        if (!integer)
          return NULL;
        converted = PyObject_Str(integer);
        Py_DECREF(integer);
      } else if (PyFloat_Check(fixed_value)) {
        converted = PyObject_Str(fixed_value);
      } else {
        return PyErr_Format(PyExc_TypeError, "Expected a string or number for fixed_value");
      }
      if (!converted)
        return NULL;
      fixed_value = converted;
    }
    fixed = python_text(fixed_value);
    if (!fixed) {
      Py_XDECREF(converted);
      return NULL;
    }
    if (!*fixed)
      fixed = NULL;
    else if (type == SDDS_CHARACTER && !valid_character_escape(fixed)) {
      Py_XDECREF(converted);
      return PyErr_Format(PyExc_ValueError, "Expected one SDDS character or escape sequence");
    } else if (SDDS_NUMERIC_TYPE(type) && !check_fixed_number(type, fixed)) {
      Py_XDECREF(converted);
      return NULL;
    }
  }
  if (type == SDDS_ENUM)
    result = SDDS_DefineEnumParameter(&dataset_f[fileIndex], name, symbol, units, description, format_string, enum_values, (char *)fixed);
  else
    result = SDDS_DefineParameter(&dataset_f[fileIndex], name, symbol, units, description, format_string, type, (char *)fixed);
  Py_XDECREF(converted);
  return PyLong_FromLong(result);
}

/**
 * @brief Defines an array in an SDDS dataset.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndex (long): Index of the dataset.
 *             - name (char*): Name of the array.
 *             - symbol (char*): Symbol for the array.
 *             - units (char*): Units of the array.
 *             - description (char*): Description of the array.
 *             - format_string (char*): Format string for the array.
 *             - type (long): Data type of the array.
 *             - field_length (long): Length of the fields in the array.
 *             - dimensions (long): Number of dimensions in the array.
 *             - group_name (char*): Name of the group to which the array belongs.
 *  - enum_values (optional): Mapping string, required only for SDDS_ENUM.
 * 
 * @return PyObject* 
 *  - Index of the defined array on success.
 *  - -1 on error.
 */
static PyObject* sddsdata_DefineArray( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  char *symbol;
  char *units;
  char *description;
  char *format_string;
  int type;
  int field_length;
  int dimensions;
  char *group_name;
  const char *enum_values = NULL;
  if (!PyArg_ParseTuple(args, "O&ssssssiii|z", parse_dataset_index, &fileIndex, &name, &symbol, &units, &description, &format_string, &group_name, &type, &field_length, &dimensions, &enum_values))
    return NULL;
  if (!check_enum_values(type, enum_values))
    return NULL;
  if (symbol) 
    if (strlen(symbol) == 0)
      symbol = NULL;
  if (units) 
    if (strlen(units) == 0)
      units = NULL;
  if (description) 
    if (strlen(description) == 0)
      description = NULL;   
  if (format_string) 
    if (strlen(format_string) == 0)
      format_string = NULL;
  if (group_name) 
    if (strlen(group_name) == 0)
      group_name = NULL;
  if (type == SDDS_ENUM)
    return PyLong_FromLong(SDDS_DefineEnumArray(&dataset_f[fileIndex], name, symbol, units, description, format_string, enum_values, field_length, dimensions, group_name));
  return PyLong_FromLong(SDDS_DefineArray(&dataset_f[fileIndex], name, symbol, units, description, format_string, type, field_length, dimensions, group_name));
}

/**
 * @brief Defines a column in an SDDS dataset.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndex (long): Index of the dataset.
 *             - name (char*): Name of the column.
 *             - symbol (char*): Symbol for the column.
 *             - units (char*): Units of the column.
 *             - description (char*): Description of the column.
 *             - format_string (char*): Format string for the column.
 *             - type (long): Data type of the column.
 *             - field_length (long): Length of the fields in the column.
 *  - enum_values (optional): Mapping string, required only for SDDS_ENUM.
 * 
 * @return PyObject* 
 *  - Index of the defined column on success.
 *  - -1 on error.
 */
static PyObject* sddsdata_DefineColumn( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  char *symbol;
  char *units;
  char *description;
  char *format_string;
  int type;
  int field_length;
  const char *enum_values = NULL;
  if (!PyArg_ParseTuple(args, "O&sssssii|z", parse_dataset_index, &fileIndex, &name, &symbol, &units, &description, &format_string, &type, &field_length, &enum_values))
    return NULL;
  if (!check_enum_values(type, enum_values))
    return NULL;
  if (symbol) 
    if (strlen(symbol) == 0)
      symbol = NULL;
  if (units) 
    if (strlen(units) == 0)
      units = NULL;
  if (description) 
    if (strlen(description) == 0)
      description = NULL;   
  if (format_string) 
    if (strlen(format_string) == 0)
      format_string = NULL;
  if (type == SDDS_ENUM)
    return PyLong_FromLong(SDDS_DefineEnumColumn(&dataset_f[fileIndex], name, symbol, units, description, format_string, enum_values, field_length));
  return PyLong_FromLong(SDDS_DefineColumn(&dataset_f[fileIndex], name, symbol, units, description, format_string, type, field_length));
}

/**
 * @brief Validates a name for SDDS compatibility.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - name (char*): The name to validate.
 * 
 * @return PyObject* A Python integer (1 if valid, 0 if invalid).
 */
static PyObject* sddsdata_IsValidName( PyObject* self, PyObject* args )
{
  char *name;
  if (!PyArg_ParseTuple(args, "s", &name)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_IsValidName(name, NULL));
}

/**
 * @brief Sets name validity flags to allow any name.
 *
 * @param self Unused.
 * @param args Unused.
 * 
 * @return PyObject* A Python integer representing the previous value of nameValidityFlags.
 */
static PyObject* sddsdata_SetNameValidityFlags( PyObject* self, PyObject* args )
{
  return PyLong_FromLong(SDDS_SetNameValidityFlags(SDDS_ALLOW_ANY_NAME));
}

/**
 * @brief Defines a simple column in an SDDS dataset.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndex (long): Index of the dataset.
 *             - name (char*): Name of the column.
 *             - units (char*): Units of the column.
 *             - type (long): Data type of the column.
 *  - enum_values (optional): Mapping string, required only for SDDS_ENUM.
 * 
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_DefineSimpleColumn( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  char *units;
  int type;
  const char *enum_values = NULL;
  if (!PyArg_ParseTuple(args, "O&ssi|z", parse_dataset_index, &fileIndex, &name, &units, &type, &enum_values))
    return NULL;
  if (!check_enum_values(type, enum_values))
    return NULL;
  if (units) 
    if (strlen(units) == 0)
      units = NULL;   
  if (type == SDDS_ENUM)
    return PyLong_FromLong(SDDS_DefineEnumColumn(&dataset_f[fileIndex], name, NULL, units, NULL, NULL, enum_values, 0) >= 0);
  return PyLong_FromLong(SDDS_DefineSimpleColumn(&dataset_f[fileIndex], name, units, type));
}

/**
 * @brief Defines a simple array in an SDDS dataset.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndex (long): Index of the dataset.
 *             - name (char*): Name of the array.
 *             - units (char*): Units of the array.
 *             - type (long): Data type of the array.
 *             - dimensions (long): Number of dimensions in the array.
 *  - enum_values (optional): Mapping string, required only for SDDS_ENUM.
 * 
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_DefineSimpleArray( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  char *units;
  int type;
  int dimensions;
  const char *enum_values = NULL;
  if (!PyArg_ParseTuple(args, "O&ssii|z", parse_dataset_index, &fileIndex, &name, &units, &type, &dimensions, &enum_values))
    return NULL;
  if (!check_enum_values(type, enum_values))
    return NULL;
  if (units) 
    if (strlen(units) == 0)
      units = NULL;
  if (type == SDDS_ENUM)
    return PyLong_FromLong(SDDS_DefineEnumArray(&dataset_f[fileIndex], name, NULL, units, NULL, NULL, enum_values, 0, dimensions, NULL) >= 0);
  return PyLong_FromLong(SDDS_DefineArray(&dataset_f[fileIndex], name, NULL, units, NULL, NULL, type, 0, dimensions, NULL) >= 0);
}

/**
 * @brief Defines a simple parameter in an SDDS dataset.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndex (long): Index of the dataset.
 *             - name (char*): Name of the parameter.
 *             - units (char*): Units of the parameter.
 *             - type (long): Data type of the parameter.
 *  - enum_values (optional): Mapping string, required only for SDDS_ENUM.
 * 
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_DefineSimpleParameter( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  char *units;
  int type;
  const char *enum_values = NULL;
  if (!PyArg_ParseTuple(args, "O&ssi|z", parse_dataset_index, &fileIndex, &name, &units, &type, &enum_values))
    return NULL;
  if (!check_enum_values(type, enum_values))
    return NULL;
  if (units) 
    if (strlen(units) == 0)
      units = NULL;   
  if (type == SDDS_ENUM)
    return PyLong_FromLong(SDDS_DefineEnumParameter(&dataset_f[fileIndex], name, NULL, units, NULL, NULL, enum_values, NULL) >= 0);
  return PyLong_FromLong(SDDS_DefineSimpleParameter(&dataset_f[fileIndex], name, units, type));
}

static int validate_fixed_values(SDDS_DATASET *dataset);

/**
 * @brief Writes the layout of an SDDS dataset.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndex (long): Index of the dataset.
 * 
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_WriteLayout( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return 0;
  }
  if (!validate_fixed_values(&dataset_f[fileIndex]))
    return NULL;
  return PyLong_FromLong(SDDS_WriteLayout(&dataset_f[fileIndex]));
}

/**
 * @brief Erases data from an SDDS dataset.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndex (long): Index of the dataset.
 * 
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_EraseData( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_EraseData(&dataset_f[fileIndex]));
}


/**
 * @brief Processes a column definition string.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndex (long): Index of the dataset.
 *             - string (char*): Column definition string.
 *             - mode (long): Mode for processing (0 for SDDS_NORMAL_DEFINITION, 1 for SDDS_WRITEONLY_DEFINITION).
 *
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_ProcessColumnString( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *string;
  int mode;
  if (!PyArg_ParseTuple(args, "O&si", parse_dataset_index, &fileIndex, &string, &mode)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_ProcessColumnString(&dataset_f[fileIndex], string, mode));
}

/**
 * @brief Processes an array definition string.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndex (long): Index of the dataset.
 *             - string (char*): Array definition string.
 *
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_ProcessArrayString( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *string;
  if (!PyArg_ParseTuple(args, "O&s", parse_dataset_index, &fileIndex, &string)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_ProcessArrayString(&dataset_f[fileIndex], string));
}

/**
 * @brief Processes a parameter definition string.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndex (long): Index of the dataset.
 *             - string (char*): Parameter definition string.
 *             - mode (long): Mode for processing (0 for SDDS_NORMAL_DEFINITION, 1 for SDDS_WRITEONLY_DEFINITION).
 *
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_ProcessParameterString( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *string;
  int mode;
  if (!PyArg_ParseTuple(args, "O&si", parse_dataset_index, &fileIndex, &string, &mode)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_ProcessParameterString(&dataset_f[fileIndex], string, mode));
}

/**
 * @brief Initializes a copy from one SDDS dataset to another.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndexTarget (long): Index of the target dataset.
 *             - fileIndexSource (long): Index of the source dataset.
 *             - filename (char*): Name of the target file (can be NULL).
 *             - filemode (char*): File mode for the target file ("r", "w", "rb", "wb", "m").
 *
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_InitializeCopy( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long fileIndexSource;
  int32_t result;
  char *filename;
  char *filemode;
  if (!PyArg_ParseTuple(args, "O&O&ss", parse_unused_dataset_index, &fileIndexTarget, parse_dataset_index, &fileIndexSource, &filename, &filemode)) {
    return 0;
  }
  if (filename)
    if (strlen(filename) == 0) 
      filename = NULL;
  INITIALIZE_FILE(result, SDDS_InitializeCopy(&dataset_f[fileIndexTarget], &dataset_f[fileIndexSource], filename, filemode));
  if (!result)
    return failed_initialization(&dataset_f[fileIndexTarget]);
  return PyLong_FromLong(1);
}

/**
 * @brief Copies the layout from one SDDS dataset to another.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndexTarget (long): Index of the target dataset.
 *             - fileIndexSource (long): Index of the source dataset.
 *
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_CopyLayout( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long fileIndexSource;
  if (!PyArg_ParseTuple(args, "O&O&", parse_dataset_index, &fileIndexTarget, parse_dataset_index, &fileIndexSource)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_CopyLayout(&dataset_f[fileIndexTarget], &dataset_f[fileIndexSource]));
}

/**
 * @brief Appends the layout of one SDDS dataset to another.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndexTarget (long): Index of the target dataset.
 *             - fileIndexSource (long): Index of the source dataset.
 *
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_AppendLayout( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long fileIndexSource;
  if (!PyArg_ParseTuple(args, "O&O&", parse_dataset_index, &fileIndexTarget, parse_dataset_index, &fileIndexSource)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_AppendLayout(&dataset_f[fileIndexTarget], &dataset_f[fileIndexSource], 0));
}

/**
 * @brief Copies a page from one SDDS dataset to another.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndexTarget (long): Index of the target dataset.
 *             - fileIndexSource (long): Index of the source dataset.
 *
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_CopyPage( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long fileIndexSource;
  if (!PyArg_ParseTuple(args, "O&O&", parse_dataset_index, &fileIndexTarget, parse_dataset_index, &fileIndexSource)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_CopyPage(&dataset_f[fileIndexTarget], &dataset_f[fileIndexSource]));
}

/**
 * @brief Copies parameters from one SDDS dataset to another.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndexTarget (long): Index of the target dataset.
 *             - fileIndexSource (long): Index of the source dataset.
 *
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_CopyParameters( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long fileIndexSource;
  if (!PyArg_ParseTuple(args, "O&O&", parse_dataset_index, &fileIndexTarget, parse_dataset_index, &fileIndexSource)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_CopyParameters(&dataset_f[fileIndexTarget], &dataset_f[fileIndexSource]));
}

/**
 * @brief Copies arrays from one SDDS dataset to another.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndexTarget (long): Index of the target dataset.
 *             - fileIndexSource (long): Index of the source dataset.
 *
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_CopyArrays( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long fileIndexSource;
  if (!PyArg_ParseTuple(args, "O&O&", parse_dataset_index, &fileIndexTarget, parse_dataset_index, &fileIndexSource)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_CopyArrays(&dataset_f[fileIndexTarget], &dataset_f[fileIndexSource]));
}

/**
 * @brief Copies columns from one SDDS dataset to another.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndexTarget (long): Index of the target dataset.
 *             - fileIndexSource (long): Index of the source dataset.
 *
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_CopyColumns( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long fileIndexSource;
  if (!PyArg_ParseTuple(args, "O&O&", parse_dataset_index, &fileIndexTarget, parse_dataset_index, &fileIndexSource)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_CopyColumns(&dataset_f[fileIndexTarget], &dataset_f[fileIndexSource]));
}

/**
 * @brief Copies a row from one SDDS dataset to another.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndexTarget (long): Index of the target dataset.
 *             - target_row (long): Row number in the target dataset.
 *             - fileIndexSource (long): Index of the source dataset.
 *             - source_row (long): Row number in the source dataset.
 *
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_CopyRow( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long long target_row;
  long fileIndexSource;
  long long source_row;
  if (!PyArg_ParseTuple(args, "O&LO&L", parse_dataset_index, &fileIndexTarget, &target_row, parse_dataset_index, &fileIndexSource, &source_row)) {
    return 0;
  }
  if (target_row < 0 || source_row < 0)
    return PyErr_Format(PyExc_IndexError, "Negative SDDS row index");
  return PyLong_FromLong(SDDS_CopyRow(&dataset_f[fileIndexTarget], target_row, &dataset_f[fileIndexSource], source_row));
}

/**
 * @brief Directly copies a row from one SDDS dataset to another.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndexTarget (long): Index of the target dataset.
 *             - target_row (long): Row number in the target dataset.
 *             - fileIndexSource (long): Index of the source dataset.
 *             - source_row (long): Row number in the source dataset.
 *
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_CopyRowDirect( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long long target_row;
  long fileIndexSource;
  long long source_row;
  if (!PyArg_ParseTuple(args, "O&LO&L", parse_dataset_index, &fileIndexTarget, &target_row, parse_dataset_index, &fileIndexSource, &source_row)) {
    return 0;
  }
  if (target_row < 0 || source_row < 0)
    return PyErr_Format(PyExc_IndexError, "Negative SDDS row index");
  return PyLong_FromLong(SDDS_CopyRowDirect(&dataset_f[fileIndexTarget], target_row, &dataset_f[fileIndexSource], source_row));
}

/**
 * @brief Copies additional rows from one SDDS dataset to another.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndexTarget (long): Index of the target dataset.
 *             - fileIndexSource (long): Index of the source dataset.
 *
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_CopyAdditionalRows( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long fileIndexSource;
  if (!PyArg_ParseTuple(args, "O&O&", parse_dataset_index, &fileIndexTarget, parse_dataset_index, &fileIndexSource)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_CopyAdditionalRows(&dataset_f[fileIndexTarget], &dataset_f[fileIndexSource]));
}

/**
 * @brief Defers saving the layout of an SDDS dataset.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndex (long): Index of the dataset.
 *             - mode (long): Mode for deferring (0 for False, 1 for True).
 *
 * @return PyObject* None.
 */
static PyObject* sddsdata_DeferSavingLayout( PyObject* self, PyObject* args )
{
  long fileIndex;
  int mode;
  if (!PyArg_ParseTuple(args, "O&i", parse_dataset_index, &fileIndex, &mode)) {
    return NULL;
  }
  SDDS_DeferSavingLayout(&dataset_f[fileIndex],mode);
  Py_RETURN_NONE;
}

/**
 * @brief Saves the layout of an SDDS dataset.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndex (long): Index of the dataset.
 *
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_SaveLayout( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_SaveLayout(&dataset_f[fileIndex]));
}

/**
 * @brief Restores the layout of an SDDS dataset.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndex (long): Index of the dataset.
 *
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_RestoreLayout( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_RestoreLayout(&dataset_f[fileIndex]));
}

/**
 * @brief Starts a page in an SDDS dataset.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndex (long): Index of the dataset.
 *             - expected_n_rows (long): Expected number of rows on the page.
 *
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_StartPage( PyObject* self, PyObject* args )
{
  long fileIndex;
  long long expected_n_rows;
  if (!PyArg_ParseTuple(args, "O&L", parse_dataset_index, &fileIndex, &expected_n_rows)) {
    return 0;
  }
  if (expected_n_rows < 0)
    return PyErr_Format(PyExc_ValueError, "Negative SDDS row count");
  return PyLong_FromLong(SDDS_StartPage(&dataset_f[fileIndex], expected_n_rows));
}

/**
 * @brief Clears the current page in an SDDS dataset.
 *
 * @param self Unused.
 * @param args A tuple containing:
 *             - fileIndex (long): Index of the dataset.
 *
 * @return PyObject* A Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_ClearPage( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_ClearPage(&dataset_f[fileIndex]));
}

/**
 * @brief Lengthens the table by adding additional rows.
 *
 * @param self Pointer to the Python self object.
 * @param args Tuple containing:
 *   - fileIndex (long): Index of the file dataset.
 *   - n_additional_rows (long): Number of rows to add.
 * @return PyObject*:
 *   - 0 on error.
 *   - 1 on success.
 */
static PyObject* sddsdata_LengthenTable( PyObject* self, PyObject* args )
{
  long fileIndex;
  long long n_additional_rows;
  if (!PyArg_ParseTuple(args, "O&L", parse_dataset_index, &fileIndex, &n_additional_rows)) {
    return 0;
  }
  if (n_additional_rows < 0)
    return PyErr_Format(PyExc_ValueError, "Negative SDDS row count");
  return PyLong_FromLong(SDDS_LengthenTable(&dataset_f[fileIndex], n_additional_rows));
}

/**
 * @brief Writes the current page of the dataset to the file.
 *
 * @param self Pointer to the Python self object.
 * @param args Tuple containing:
 *   - fileIndex (long): Index of the file dataset.
 * @return PyObject*:
 *   - 0 on error.
 *   - 1 on success.
 */
static PyObject* sddsdata_WritePage( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_WritePage(&dataset_f[fileIndex]));
}

/**
 * @brief Updates the page based on the specified mode.
 *
 * @param self Pointer to the Python self object.
 * @param args Tuple containing:
 *   - fileIndex (long): Index of the file dataset.
 *   - mode (long): Update mode.
 * @return PyObject*:
 *   - 0 on error.
 *   - 1 on success.
 */
static PyObject* sddsdata_UpdatePage( PyObject* self, PyObject* args )
{
  long fileIndex;
  uint32_t mode;
  if (!PyArg_ParseTuple(args, "O&O&", parse_dataset_index, &fileIndex, parse_uint32, &mode)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_UpdatePage(&dataset_f[fileIndex], mode));
}

/**
 * @brief Initializes a headerless input for a dataset file.
 *
 * @param self Pointer to the Python self object.
 * @param args Tuple containing:
 *   - fileIndex (long): Index of the file dataset.
 *   - filename (char*): Name of the file to initialize.
 * @return PyObject*:
 *   - 0 on error.
 *   - 1 on success.
 */
static PyObject* sddsdata_InitHeaderlessInput( PyObject* self, PyObject* args )
{
  long fileIndex;
  int32_t result;
  char *filename;
  if (!PyArg_ParseTuple(args, "O&s", parse_unused_dataset_index, &fileIndex, &filename)) {
    return 0;
  }
  INITIALIZE_FILE(result, SDDS_InitializeHeaderlessInput(&dataset_f[fileIndex], filename));
  if (!result || !SDDS_SaveLayout(&dataset_f[fileIndex]))
    return failed_initialization(&dataset_f[fileIndex]);
  return PyLong_FromLong(1);
}

/**
 * @brief Reads the current page from the dataset file.
 *
 * @param self Pointer to the Python self object.
 * @param args Tuple containing:
 *   - fileIndex (long): Index of the file dataset.
 * @return PyObject*:
 *   - 0 on error.
 *   - -1 on EOF.
 *   - Page number on success.
 */
static PyObject* sddsdata_ReadPage( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_ReadPage(&dataset_f[fileIndex]));
}

/**
 * @brief Reads a sparse page from the dataset file.
 *
 * @param self Pointer to the Python self object.
 * @param args Tuple containing:
 *   - fileIndex (long): Index of the file dataset.
 *   - sparse_interval (long): Interval for sparse reading.
 *   - sparse_offset (long): Offset for sparse reading.
 * @return PyObject*:
 *   - 0 on error.
 *   - -1 on EOF.
 *   - Page number on success.
 */
static PyObject* sddsdata_ReadPageSparse( PyObject* self, PyObject* args )
{
  long fileIndex;
  long long sparse_interval;
  long long sparse_offset;
  if (!PyArg_ParseTuple(args, "O&LL", parse_dataset_index, &fileIndex, &sparse_interval, &sparse_offset)) {
    return 0;
  }
  if (sparse_interval <= 0 || sparse_offset < 0)
    return PyErr_Format(PyExc_ValueError, "Expected a positive sparse interval and nonnegative offset");
  if (dataset_f[fileIndex].layout.data_mode.mode == SDDS_ASCII && sparse_offset % sparse_interval) {
    /* The toolkit ASCII reader applies its stride from row zero, even after
     * skipping rows. Read the suffix with all enum validation intact, then
     * stride relative to its first row, as the binary reader does. */
    SDDS_DATASET *dataset = &dataset_f[fileIndex];
    int32_t page = SDDS_ReadPageSparse(dataset, 0, 1, sparse_offset, 0);
    if (page > 0 && dataset->n_rows > 1) {
      int64_t row;
      for (row = 0; row < dataset->n_rows; row++)
        dataset->row_flag[row] = row % sparse_interval == 0;
      if (!SDDS_DeleteUnsetRows(dataset))
        return PyLong_FromLong(0);
    }
    return PyLong_FromLong(page);
  }
  return PyLong_FromLong(SDDS_ReadPageSparse(&dataset_f[fileIndex], 0, sparse_interval, sparse_offset, 0));
}

/**
 * @brief Reads the last rows of the current page from the dataset file.
 *
 * @param self Pointer to the Python self object.
 * @param args Tuple containing:
 *   - fileIndex (long): Index of the file dataset.
 *   - last_rows (long): Number of last rows to read.
 * @return PyObject*:
 *   - 0 on error.
 *   - -1 on EOF.
 *   - Page number on success.
 */
static PyObject* sddsdata_ReadPageLastRows( PyObject* self, PyObject* args )
{
  long fileIndex;
  long long last_rows;
  SDDS_DATASET *dataset;
  int32_t page;
  if (!PyArg_ParseTuple(args, "O&L", parse_dataset_index, &fileIndex, &last_rows)) {
    return 0;
  }
  if (last_rows <= 0)
    return PyErr_Format(PyExc_ValueError, "Expected a positive SDDS row count");
  dataset = &dataset_f[fileIndex];
  page = SDDS_ReadPageLastRows(dataset, last_rows);
  /* Without an ASCII row count the toolkit cannot compute the starting
   * offset in advance, so it returns the full page. Keep just its tail. */
  if (page > 0 && dataset->layout.data_mode.mode == SDDS_ASCII &&
      dataset->layout.data_mode.no_row_counts && dataset->n_rows > last_rows) {
    int64_t row;
    for (row = 0; row < dataset->n_rows; row++)
      dataset->row_flag[row] = row >= dataset->n_rows - last_rows;
    if (!SDDS_DeleteUnsetRows(dataset))
      return PyLong_FromLong(0);
  }
  return PyLong_FromLong(page);
}

/**
 * @brief Gets the number of rows in the dataset.
 *
 * @param self Pointer to the Python self object.
 * @param args Tuple containing:
 *   - fileIndex (long): Index of the file dataset.
 * @return PyObject*:
 *   - Number of rows in the dataset.
 */
static PyObject* sddsdata_RowCount( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return 0;
  }
  return PyLong_FromLongLong((long long)SDDS_RowCount(&dataset_f[fileIndex]));
}

/**
 * @brief Sets the column flags for the dataset.
 *
 * @param self Pointer to the Python self object.
 * @param args Tuple containing:
 *   - fileIndex (long): Index of the file dataset.
 *   - column_flag_value (long): Flag value (valid values: 0, 1).
 * @return PyObject*:
 *   - 0 on error.
 *   - 1 on success.
 */
static PyObject* sddsdata_SetColumnFlags( PyObject* self, PyObject* args )
{
  long fileIndex;
  int column_flag_value;
  if (!PyArg_ParseTuple(args, "O&i", parse_dataset_index, &fileIndex, &column_flag_value)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_SetColumnFlags(&dataset_f[fileIndex], column_flag_value));
}

/**
 * @brief Sets the row flags for the dataset.
 *
 * @param self Pointer to the Python self object.
 * @param args Tuple containing:
 *   - fileIndex (long): Index of the file dataset.
 *   - row_flag_value (long): Flag value (valid values: 0, 1).
 * @return PyObject*:
 *   - 0 on error.
 *   - 1 on success.
 */
static PyObject* sddsdata_SetRowFlags( PyObject* self, PyObject* args )
{
  long fileIndex;
  int row_flag_value;
  if (!PyArg_ParseTuple(args, "O&i", parse_dataset_index, &fileIndex, &row_flag_value)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_SetRowFlags(&dataset_f[fileIndex], row_flag_value));
}

/**
 * @brief Gets the flag value for a specific row in the dataset.
 *
 * @param self Pointer to the Python self object.
 * @param args Tuple containing:
 *   - fileIndex (long): Index of the file dataset.
 *   - row (long): Row number for which the flag is retrieved.
 * @return PyObject*:
 *   - -1 on error.
 *   - Row flag on success.
 */
static PyObject* sddsdata_GetRowFlag( PyObject* self, PyObject* args )
{
  long fileIndex;
  long long row;
  if (!PyArg_ParseTuple(args, "O&L", parse_dataset_index, &fileIndex, &row)) {
    return NULL;
  }
  if (row < 0)
    return PyErr_Format(PyExc_IndexError, "Negative SDDS row index");
  return PyLong_FromLong(SDDS_GetRowFlag(&dataset_f[fileIndex], row));
}

/**
 * @brief Deletes a column from the dataset.
 * @param self Python object (unused).
 * @param args Python arguments tuple containing:
 *  - fileIndex (long): Index of the dataset file.
 *  - column_name (char*): Name of the column to delete.
 * @return PyObject*:
 *  - PyLong(0) on error.
 *  - PyLong(1) on success.
 */
static PyObject* sddsdata_DeleteColumn( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *column_name;
  if (!PyArg_ParseTuple(args, "O&s", parse_dataset_index, &fileIndex, &column_name)) {
    return 0;
  }
  /* The current toolkit implementation unconditionally calls SDDS_Bomb,
   * which would terminate the Python interpreter. */
  return PyErr_Format(PyExc_NotImplementedError, "The SDDS toolkit does not support in-place column deletion");
}

/**
 * @brief Deletes a parameter from the dataset.
 * @param self Python object (unused).
 * @param args Python arguments tuple containing:
 *  - fileIndex (long): Index of the dataset file.
 *  - parameter_name (char*): Name of the parameter to delete.
 * @return PyObject*:
 *  - PyLong(0) on error.
 *  - PyLong(1) on success.
 */
static PyObject* sddsdata_DeleteParameter( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *parameter_name;
  if (!PyArg_ParseTuple(args, "O&s", parse_dataset_index, &fileIndex, &parameter_name)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_DeleteParameter(&dataset_f[fileIndex], parameter_name));
}

/**
 * @brief Deletes all unset columns in the dataset.
 * @param self Python object (unused).
 * @param args Python arguments tuple containing:
 *  - fileIndex (long): Index of the dataset file.
 * @return PyObject*:
 *  - PyLong(0) on error.
 *  - PyLong(1) on success.
 */
static PyObject* sddsdata_DeleteUnsetColumns( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return 0;
  }
  /* SDDS_DeleteUnsetColumns delegates each deletion to SDDS_DeleteColumn. */
  if (dataset_f[fileIndex].column_flag) {
    int32_t i;
    for (i = 0; i < dataset_f[fileIndex].layout.n_columns; i++)
      if (!dataset_f[fileIndex].column_flag[i])
        return PyErr_Format(PyExc_NotImplementedError, "The SDDS toolkit does not support in-place column deletion");
  }
  return PyLong_FromLong(1);
}

/**
 * @brief Deletes all unset rows in the dataset.
 * @param self Python object (unused).
 * @param args Python arguments tuple containing:
 *  - fileIndex (long): Index of the dataset file.
 * @return PyObject*:
 *  - PyLong(0) on error.
 *  - PyLong(1) on success.
 */
static PyObject* sddsdata_DeleteUnsetRows( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_DeleteUnsetRows(&dataset_f[fileIndex]));
}

/**
 * @brief Gets the count of columns in the dataset.
 * @param self Python object (unused).
 * @param args Python arguments tuple containing:
 *  - fileIndex (long): Index of the dataset file.
 * @return PyObject*: Number of columns as PyLong.
 */
static PyObject* sddsdata_ColumnCount( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_ColumnCount(&dataset_f[fileIndex]));
}

/**
 * @brief Gets the count of arrays in the dataset.
 * @param self Python object (unused).
 * @param args Python arguments tuple containing:
 *  - fileIndex (long): Index of the dataset file.
 * @return PyObject*: Number of arrays as PyLong.
 */
static PyObject* sddsdata_ArrayCount( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_ArrayCount(&dataset_f[fileIndex]));
}

/**
 * @brief Gets the count of parameters in the dataset.
 * @param self Python object (unused).
 * @param args Python arguments tuple containing:
 *  - fileIndex (long): Index of the dataset file.
 * @return PyObject*: Number of parameters as PyLong.
 */
static PyObject* sddsdata_ParameterCount( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_ParameterCount(&dataset_f[fileIndex]));
}

/**
 * @brief Gets the description (text and contents) of the dataset.
 * @param self Python object (unused).
 * @param args Python arguments tuple containing:
 *  - fileIndex (long): Index of the dataset file.
 * @return PyObject*:
 *  - PyList of [text, contents] on success.
 *  - NULL on error.
 */
static PyObject* sddsdata_GetDescription( PyObject* self, PyObject* args )
{
  long fileIndex;
  SDDS_LAYOUT *layout;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex))
    return NULL;
  layout = &dataset_f[fileIndex].layout;
  return Py_BuildValue("[ss]", text_or_empty(layout->description), text_or_empty(layout->contents));
}

/**
 * @brief Retrieves the description text for a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Index of the dataset file.
 * @return Python string containing the description text, or NULL on error.
 */
static PyObject* sddsdata_GetDescriptionText( PyObject* self, PyObject* args )
{
  long fileIndex;
  SDDS_LAYOUT *layout;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex))
    return NULL;
  layout = &dataset_f[fileIndex].layout;
  return PyUnicode_FromString(text_or_empty(layout->description));
}

/**
 * @brief Retrieves the description contents for a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Index of the dataset file.
 * @return Python string containing the description contents, or NULL on error.
 */
static PyObject* sddsdata_GetDescriptionContents( PyObject* self, PyObject* args )
{
  long fileIndex;
  SDDS_LAYOUT *layout;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex))
    return NULL;
  layout = &dataset_f[fileIndex].layout;
  return PyUnicode_FromString(text_or_empty(layout->contents));
}

/** @brief Return a copy of the SDDS error stack without clearing or printing it. */
static PyObject* sddsdata_GetErrorMessages(PyObject *self, PyObject *args)
{
  int32_t i, count;
  char **messages = SDDS_GetErrorMessages(&count, SDDS_ALL_GetErrorMessages);
  PyObject *result = PyList_New(count);
  for (i = 0; result && i < count; i++) {
    PyObject *message = PyUnicode_DecodeUTF8(messages[i], strlen(messages[i]), "replace");
    if (!message) {
      Py_CLEAR(result);
      break;
    }
    PyList_SET_ITEM(result, i, message);
  }
  SDDS_FreeStringArray(messages, count);
  SDDS_Free(messages);
  return result;
}

/**
 * @brief Returns the number of errors recorded.
 * 
 * @param self Python object (unused).
 * @param args Python tuple (unused).
 * @return Python integer representing the number of errors.
 */
static PyObject* sddsdata_NumberOfErrors( PyObject* self, PyObject* args ) 
{
  return PyLong_FromLong(SDDS_NumberOfErrors());
}

/**
 * @brief Clears all recorded errors.
 * 
 * @param self Python object (unused).
 * @param args Python tuple (unused).
 * @return Python None.
 */
static PyObject* sddsdata_ClearErrors( PyObject* self, PyObject* args ) 
{
  SDDS_ClearErrors();
  Py_RETURN_NONE;
}

/**
 * @brief Sets an error description.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `error_text` (char*): Description of the error.
 * @return Python None, or NULL on error.
 */
static PyObject* sddsdata_SetError( PyObject* self, PyObject* args ) 
{
  char *error_text;
  if (!PyArg_ParseTuple(args, "s", &error_text)) {
    return NULL;
  }
  SDDS_SetError(error_text);
  Py_RETURN_NONE;
}

/**
 * @brief Displays a message on stderr and exits the program.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `message` (char*): Message to display.
 * @return Python None, or NULL on error.
 */
static PyObject* sddsdata_Bomb( PyObject* self, PyObject* args ) 
{
  char *message;
  if (!PyArg_ParseTuple(args, "s", &message)) {
    return NULL;
  }
  SDDS_Bomb(message);
  Py_RETURN_NONE;
}

/**
 * @brief Displays a warning message on stderr.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `message` (char*): Warning message to display.
 * @return Python None, or NULL on error.
 */
static PyObject* sddsdata_Warning( PyObject* self, PyObject* args ) 
{
  char *message;
  if (!PyArg_ParseTuple(args, "s", &message)) {
    return NULL;
  }
  SDDS_Warning(message);
  Py_RETURN_NONE;
}

/**
 * @brief Registers a program name for use in error messages.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `name` (char*): Name of the program.
 * @return Python None, or NULL on error.
 */
static PyObject* sddsdata_RegisterProgramName( PyObject* self, PyObject* args ) 
{
  char *name;
  if (!PyArg_ParseTuple(args, "s", &name)) {
    return NULL;
  }
  SDDS_RegisterProgramName(name);
  Py_RETURN_NONE;
}

/**
 * @brief Prints error messages based on the provided mode.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `mode` (long): Error print mode. Valid values: 0, 1, 2, 3.
 * @return Python None, or NULL on error.
 */
static PyObject* sddsdata_PrintErrors( PyObject* self, PyObject* args ) 
{
  int mode;
  if (!PyArg_ParseTuple(args, "i", &mode)) {
    return NULL;
  }
  SDDS_PrintErrors(stderr, mode);
  Py_RETURN_NONE;
}

/**
 * @brief Transfers a column definition from one dataset to another.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndexTarget` (long): Target dataset index.
 *             - `fileIndexSource` (long): Source dataset index.
 *             - `name` (char*): Name of the column to transfer.
 *             - `newName` (char*): New name for the column (optional).
 * @return Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_TransferColumnDefinition( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long fileIndexSource;
  char *name;
  char *newName;
  if (!PyArg_ParseTuple(args, "O&O&ss", parse_dataset_index, &fileIndexTarget, parse_dataset_index, &fileIndexSource, &name, &newName)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_TransferColumnDefinition(&dataset_f[fileIndexTarget], &dataset_f[fileIndexSource], name, newName));
}

/**
 * @brief Transfers an array definition from one dataset to another.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndexTarget` (long): Target dataset index.
 *             - `fileIndexSource` (long): Source dataset index.
 *             - `name` (char*): Name of the array to transfer.
 *             - `newName` (char*): New name for the array (optional).
 * @return Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_TransferArrayDefinition( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long fileIndexSource;
  char *name;
  char *newName;
  if (!PyArg_ParseTuple(args, "O&O&ss", parse_dataset_index, &fileIndexTarget, parse_dataset_index, &fileIndexSource, &name, &newName)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_TransferArrayDefinition(&dataset_f[fileIndexTarget], &dataset_f[fileIndexSource], name, newName));
}

/**
 * @brief Transfers a parameter definition from one dataset to another.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndexTarget` (long): Target dataset index.
 *             - `fileIndexSource` (long): Source dataset index.
 *             - `name` (char*): Name of the parameter to transfer.
 *             - `newName` (char*): New name for the parameter (optional).
 * @return Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_TransferParameterDefinition( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long fileIndexSource;
  char *name;
  char *newName;
  if (!PyArg_ParseTuple(args, "O&O&ss", parse_dataset_index, &fileIndexTarget, parse_dataset_index, &fileIndexSource, &name, &newName)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_TransferParameterDefinition(&dataset_f[fileIndexTarget], &dataset_f[fileIndexSource], name, newName));
}

/**
 * @brief Defines a column in one dataset based on a parameter in another dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndexTarget` (long): Target dataset index.
 *             - `fileIndexSource` (long): Source dataset index.
 *             - `name` (char*): Name of the parameter to base the column on.
 *             - `newName` (char*): New name for the column (optional).
 * @return Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_DefineColumnLikeParameter( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long fileIndexSource;
  char *name;
  char *newName;
  if (!PyArg_ParseTuple(args, "O&O&ss", parse_dataset_index, &fileIndexTarget, parse_dataset_index, &fileIndexSource, &name, &newName)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_DefineColumnLikeParameter(&dataset_f[fileIndexTarget], &dataset_f[fileIndexSource], name, newName));
}

/**
 * @brief Defines a parameter in one dataset based on a column in another dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndexTarget` (long): Target dataset index.
 *             - `fileIndexSource` (long): Source dataset index.
 *             - `name` (char*): Name of the column to base the parameter on.
 *             - `newName` (char*): New name for the parameter (optional).
 * @return Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_DefineParameterLikeColumn( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long fileIndexSource;
  char *name;
  char *newName;
  if (!PyArg_ParseTuple(args, "O&O&ss", parse_dataset_index, &fileIndexTarget, parse_dataset_index, &fileIndexSource, &name, &newName)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_DefineParameterLikeColumn(&dataset_f[fileIndexTarget], &dataset_f[fileIndexSource], name, newName));
}

/**
 * @brief Transfers all column definitions from one dataset to another.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndexTarget` (long): Target dataset index.
 *             - `fileIndexSource` (long): Source dataset index.
 *             - `mode` (long): Transfer mode. Valid values: 0, 1, 2, 3.
 * @return Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_TransferAllColumnDefinitions( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long fileIndexSource;
  uint32_t mode;
  if (!PyArg_ParseTuple(args, "O&O&O&", parse_dataset_index, &fileIndexTarget, parse_dataset_index, &fileIndexSource, parse_uint32, &mode)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_TransferAllColumnDefinitions(&dataset_f[fileIndexTarget], &dataset_f[fileIndexSource], mode));
}

/**
 * @brief Transfers all array definitions from one dataset to another.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndexTarget` (long): Target dataset index.
 *             - `fileIndexSource` (long): Source dataset index.
 *             - `mode` (long): Transfer mode. Valid values: 0, 1, 2, 3.
 * @return Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_TransferAllArrayDefinitions( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long fileIndexSource;
  uint32_t mode;
  if (!PyArg_ParseTuple(args, "O&O&O&", parse_dataset_index, &fileIndexTarget, parse_dataset_index, &fileIndexSource, parse_uint32, &mode)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_TransferAllArrayDefinitions(&dataset_f[fileIndexTarget], &dataset_f[fileIndexSource], mode));
}

/**
 * @brief Transfers all parameter definitions from one dataset to another.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndexTarget` (long): Target dataset index.
 *             - `fileIndexSource` (long): Source dataset index.
 *             - `mode` (long): Transfer mode. Valid values: 0, 1, 2, 3.
 * @return Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_TransferAllParameterDefinitions( PyObject* self, PyObject* args )
{
  long fileIndexTarget;
  long fileIndexSource;
  uint32_t mode;
  if (!PyArg_ParseTuple(args, "O&O&O&", parse_dataset_index, &fileIndexTarget, parse_dataset_index, &fileIndexSource, parse_uint32, &mode)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_TransferAllParameterDefinitions(&dataset_f[fileIndexTarget], &dataset_f[fileIndexSource], mode));
}

/**
 * @brief Retrieves the index of a column in a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Dataset index.
 *             - `name` (char*): Name of the column.
 * @return Python integer (index on success, -1 on error).
 */
static PyObject* sddsdata_GetColumnIndex( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  if (!PyArg_ParseTuple(args, "O&s", parse_dataset_index, &fileIndex, &name)) {
    return NULL;
  }
  return PyLong_FromLong(SDDS_GetColumnIndex(&dataset_f[fileIndex], name));
}

/**
 * @brief Retrieves the index of an array in a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Dataset index.
 *             - `name` (char*): Name of the array.
 * @return Python integer (index on success, -1 on error).
 */
static PyObject* sddsdata_GetArrayIndex( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  if (!PyArg_ParseTuple(args, "O&s", parse_dataset_index, &fileIndex, &name)) {
    return NULL;
  }
  return PyLong_FromLong(SDDS_GetArrayIndex(&dataset_f[fileIndex], name));
}

/**
 * @brief Retrieves the index of a parameter in a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Dataset index.
 *             - `name` (char*): Name of the parameter.
 * @return Python integer (index on success, -1 on error).
 */
static PyObject* sddsdata_GetParameterIndex( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  if (!PyArg_ParseTuple(args, "O&s", parse_dataset_index, &fileIndex, &name)) {
    return NULL;
  }
  return PyLong_FromLong(SDDS_GetParameterIndex(&dataset_f[fileIndex], name));
}

/**
 * @brief Retrieves the type of a column in a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Dataset index.
 *             - `index` (long): Column index.
 * @return Python integer (type on success, 0 on error).
 */
static PyObject* sddsdata_GetColumnType( PyObject* self, PyObject* args )
{
  long fileIndex;
  int index;
  if (!PyArg_ParseTuple(args, "O&i", parse_dataset_index, &fileIndex, &index)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_GetColumnType(&dataset_f[fileIndex], index));
}

/**
 * @brief Retrieves the type of an array in a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Dataset index.
 *             - `index` (long): Array index.
 * @return Python integer (type on success, 0 on error).
 */
static PyObject* sddsdata_GetArrayType( PyObject* self, PyObject* args )
{
  long fileIndex;
  int index;
  if (!PyArg_ParseTuple(args, "O&i", parse_dataset_index, &fileIndex, &index)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_GetArrayType(&dataset_f[fileIndex], index));
}

/**
 * @brief Retrieves the type of a column by name in a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Dataset index.
 *             - `name` (char*): Name of the column.
 * @return Python integer (type on success, 0 on error).
 */
static PyObject* sddsdata_GetNamedColumnType( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  if (!PyArg_ParseTuple(args, "O&s", parse_dataset_index, &fileIndex, &name)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_GetNamedColumnType(&dataset_f[fileIndex], name));
}

/**
 * @brief Retrieves the type of an array by name in a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Dataset index.
 *             - `name` (char*): Name of the array.
 * @return Python integer (type on success, 0 on error).
 */
static PyObject* sddsdata_GetNamedArrayType( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  if (!PyArg_ParseTuple(args, "O&s", parse_dataset_index, &fileIndex, &name)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_GetNamedArrayType(&dataset_f[fileIndex], name));
}

/**
 * @brief Retrieves the definition of a column in a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Dataset index.
 *             - `name` (char*): Name of the column.
 * @return Python list containing column attributes on success, NULL on error.
 */
static PyObject* sddsdata_GetColumnDefinition( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  int32_t index;
  COLUMN_DEFINITION *d;
  if (!PyArg_ParseTuple(args, "O&s", parse_dataset_index, &fileIndex, &name))
    return NULL;
  index = SDDS_GetColumnIndex(&dataset_f[fileIndex], name);
  if (index < 0)
    return PyErr_Format(PyExc_KeyError, "Unknown SDDS column '%s'", name);
  d = &dataset_f[fileIndex].layout.column_definition[index];
  return Py_BuildValue(d->type == SDDS_ENUM ? "[ssssiis]" : "[ssssii]",
                       text_or_empty(d->symbol), text_or_empty(d->units),
                       text_or_empty(d->description), text_or_empty(d->format_string),
                       d->type, d->field_length,
                       d->enum_values);
}

/**
 * @brief Retrieves the definition of an array in a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Dataset index.
 *             - `name` (char*): Name of the array.
 * @return Python list containing array attributes on success, NULL on error.
 */
static PyObject* sddsdata_GetArrayDefinition( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  int32_t index;
  ARRAY_DEFINITION *d;
  if (!PyArg_ParseTuple(args, "O&s", parse_dataset_index, &fileIndex, &name))
    return NULL;
  index = SDDS_GetArrayIndex(&dataset_f[fileIndex], name);
  if (index < 0)
    return PyErr_Format(PyExc_KeyError, "Unknown SDDS array '%s'", name);
  d = &dataset_f[fileIndex].layout.array_definition[index];
  return Py_BuildValue(d->type == SDDS_ENUM ? "[sssssiiis]" : "[sssssiii]",
                       text_or_empty(d->symbol), text_or_empty(d->units),
                       text_or_empty(d->description), text_or_empty(d->format_string),
                       text_or_empty(d->group_name), d->type, d->field_length, d->dimensions,
                       d->enum_values);
}

/**
 * @brief Retrieves the type of a parameter in a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Dataset index.
 *             - `index` (long): Parameter index.
 * @return Python integer (type on success, 0 on error).
 */
static PyObject* sddsdata_GetParameterType( PyObject* self, PyObject* args )
{
  long fileIndex;
  int index;
  if (!PyArg_ParseTuple(args, "O&i", parse_dataset_index, &fileIndex, &index)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_GetParameterType(&dataset_f[fileIndex], index));
}

/**
 * @brief Retrieves the type of a parameter by name in a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Dataset index.
 *             - `name` (char*): Name of the parameter.
 * @return Python integer (type on success, 0 on error).
 */
static PyObject* sddsdata_GetNamedParameterType( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  if (!PyArg_ParseTuple(args, "O&s", parse_dataset_index, &fileIndex, &name)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_GetNamedParameterType(&dataset_f[fileIndex], name));  
}

/**
 * @brief Retrieves the definition of a parameter in a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Dataset index.
 *             - `name` (char*): Name of the parameter.
 * @return Python list containing parameter attributes on success, NULL on error.
 */
static PyObject* sddsdata_GetParameterDefinition( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  int32_t index;
  PARAMETER_DEFINITION *d;
  if (!PyArg_ParseTuple(args, "O&s", parse_dataset_index, &fileIndex, &name))
    return NULL;
  index = SDDS_GetParameterIndex(&dataset_f[fileIndex], name);
  if (index < 0)
    return PyErr_Format(PyExc_KeyError, "Unknown SDDS parameter '%s'", name);
  d = &dataset_f[fileIndex].layout.parameter_definition[index];
  /* The Python definition list uses "" for a non-fixed parameter. An
   * explicitly fixed empty string needs an unambiguous SDDS escape. */
  const char *fixed = text_or_empty(d->fixed_value);
  if (d->type == SDDS_STRING && d->fixed_value && !*fixed)
    fixed = "\\000";
  return Py_BuildValue(d->type == SDDS_ENUM ? "[ssssiss]" : "[ssssis]",
                       text_or_empty(d->symbol), text_or_empty(d->units),
                       text_or_empty(d->description), text_or_empty(d->format_string),
                       d->type, fixed,
                       d->enum_values);
}

/**
 * @brief Retrieves the size of a given SDDS data type.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `type` (long): SDDS data type.
 * @return Python integer (size on success, -1 on error).
 */
static PyObject* sddsdata_GetTypeSize( PyObject* self, PyObject* args )
{
  int type;
  if (!PyArg_ParseTuple(args, "i", &type)) {
    return NULL;
  }
  return PyLong_FromLong(SDDS_GetTypeSize(type));
}

/**
 * @brief Retrieves the name of a given SDDS data type.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `type` (long): SDDS data type.
 * @return Python string (type name on success, NULL on error).
 */
static PyObject* sddsdata_GetTypeName( PyObject* self, PyObject* args )
{
  int type;
  char *name;
  if (!PyArg_ParseTuple(args, "i", &type)) {
    return NULL;
  }
  name = SDDS_GetTypeName(type);
  if (name) {
    PyObject *result = PyUnicode_FromString(name);
    SDDS_Free(name);
    return result;
  }
  return PyErr_Format(PyExc_ValueError, "sdds.GetTypeName: %d is an invalid SDDS data type", type);
}

/**
 * @brief Identifies the SDDS data type for a given type name.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `typeName` (char*): Name of the data type (e.g., double, float).
 * @return Python integer (type on success, 0 on error).
 */
static PyObject* sddsdata_IdentifyType( PyObject* self, PyObject* args )
{
  char *typeName;
  if (!PyArg_ParseTuple(args, "s", &typeName)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_IdentifyType(typeName));
}

/**
 * @brief Verifies the existence and type of a column in a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Dataset index.
 *             - `name` (char*): Column name.
 *             - `units` (char*): Expected units.
 *             - `type` (long): Expected type.
 * @return Python integer indicating the check status.
 */
static PyObject* sddsdata_CheckColumn( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  char *units;
  int type;
  if (!PyArg_ParseTuple(args, "O&ssi", parse_dataset_index, &fileIndex, &name, &units, &type)) {
    return NULL;
  }
  return PyLong_FromLong(SDDS_CheckColumn(&dataset_f[fileIndex], name, units, type, stderr));
}

/**
 * @brief Verifies the existence and type of an array in a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Dataset index.
 *             - `name` (char*): Array name.
 *             - `units` (char*): Expected units.
 *             - `type` (long): Expected type.
 * @return Python integer indicating the check status.
 */
static PyObject* sddsdata_CheckArray( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  char *units;
  int type;
  if (!PyArg_ParseTuple(args, "O&ssi", parse_dataset_index, &fileIndex, &name, &units, &type)) {
    return NULL;
  }
  return PyLong_FromLong(SDDS_CheckArray(&dataset_f[fileIndex], name, units, type, stderr));
}

/**
 * @brief Verifies the existence and type of a parameter in a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Dataset index.
 *             - `name` (char*): Parameter name.
 *             - `units` (char*): Expected units.
 *             - `type` (long): Expected type.
 * @return Python integer indicating the check status.
 */
static PyObject* sddsdata_CheckParameter( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  char *units;
  int type;
  if (!PyArg_ParseTuple(args, "O&ssi", parse_dataset_index, &fileIndex, &name, &units, &type)) {
    return NULL;
  }
  return PyLong_FromLong(SDDS_CheckParameter(&dataset_f[fileIndex], name, units, type, stderr));
}

/**
 * @brief Determines if a string contains whitespace.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `string` (char*): String to check.
 * @return Python integer (1 if true, 0 otherwise).
 */
static PyObject* sddsdata_HasWhitespace( PyObject* self, PyObject* args )
{
  char *string;
  if (!PyArg_ParseTuple(args, "s", &string)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_HasWhitespace(string));
}

/**
 * @brief Checks if a string is blank.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `s` (char*): String to check.
 * @return Python integer (1 if true, 0 otherwise).
 */
static PyObject* sddsdata_StringIsBlank( PyObject* self, PyObject* args )
{
  char *s;
  if (!PyArg_ParseTuple(args, "s", &s)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_StringIsBlank(s));
}

/**
 * @brief Applies a scaling factor to a parameter in a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Dataset index.
 *             - `name` (char*): Parameter name.
 *             - `factor` (double): Scaling factor.
 * @return Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_ApplyFactorToParameter( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  double factor;
  if (!PyArg_ParseTuple(args, "O&sd", parse_dataset_index, &fileIndex, &name, &factor)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_ApplyFactorToParameter(&dataset_f[fileIndex], name, factor));
}

/**
 * @brief Applies a scaling factor to a column in a dataset.
 * 
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *             - `fileIndex` (long): Dataset index.
 *             - `name` (char*): Column name.
 *             - `factor` (double): Scaling factor.
 * @return Python integer (1 on success, 0 on error).
 */
static PyObject* sddsdata_ApplyFactorToColumn( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *name;
  double factor;
  if (!PyArg_ParseTuple(args, "O&sd", parse_dataset_index, &fileIndex, &name, &factor)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_ApplyFactorToColumn(&dataset_f[fileIndex], name, factor));
}

/**
 * @brief Deletes fixed parameter values for a given dataset.
 *
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *        - fileIndex: Index of the dataset file.
 * 
 * @return PyObject*:
 *         - 0 on error.
 *         - 1 on success.
 */
static PyObject* sddsdata_DeleteParameterFixedValues( PyObject* self, PyObject* args )
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_DeleteParameterFixedValues(&dataset_f[fileIndex]));
}

/**
 * @brief Sets the data mode for a given dataset.
 *
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *        - fileIndex: Index of the dataset file.
 *        - newmode: New data mode to be set.
 * 
 * @return PyObject*:
 *         - 0 on error.
 *         - 1 on success.
 */
static PyObject* sddsdata_SetDataMode( PyObject* self, PyObject* args )
{
  long fileIndex;
  int newmode;
  if (!PyArg_ParseTuple(args, "O&i", parse_dataset_index, &fileIndex, &newmode)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_SetDataMode(&dataset_f[fileIndex], newmode));
}

/**
 * @brief Checks the validity of a dataset.
 *
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *        - fileIndex: Index of the dataset file.
 *        - caller: Caller information string.
 * 
 * @return PyObject*:
 *         - 0 on error.
 *         - 1 on success.
 */
static PyObject* sddsdata_CheckDataset( PyObject* self, PyObject* args )
{
  long fileIndex;
  char *caller;
  if (!PyArg_ParseTuple(args, "O&s", parse_dataset_index, &fileIndex, &caller)) {
    return 0;
  }
  return PyLong_FromLong(SDDS_CheckDataset(&dataset_f[fileIndex], caller));
}

/**
 * @brief Sets the auto-check mode for datasets.
 *
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *        - newMode: New auto-check mode (0 or 1).
 * 
 * @return PyObject*: Previous mode.
 */
static PyObject* sddsdata_SetAutoCheckMode( PyObject* self, PyObject* args )
{
  uint32_t newMode;
  if (!PyArg_ParseTuple(args, "O&", parse_uint32, &newMode)) {
    return 0;
  }
  return PyLong_FromUnsignedLong(SDDS_SetAutoCheckMode(newMode));
}

typedef char **(*NameLookup)(SDDS_DATASET *, int32_t *);

/** @brief Copy all selected names or one name at a checked index. */
static PyObject *get_names(PyObject *args, NameLookup lookup, int single)
{
  long fileIndex, index;
  int32_t i, count;
  char **names;
  PyObject *result;
  if (!PyArg_ParseTuple(args, single ? "O&l" : "O&", parse_dataset_index, &fileIndex, &index))
    return NULL;
  names = lookup(&dataset_f[fileIndex], &count);
  if (!names)
    return PyErr_Format(PyExc_RuntimeError, "Unable to retrieve SDDS field names");
  if (single) {
    if (index < 0 || index >= count)
      result = PyErr_Format(PyExc_IndexError, "SDDS field index %ld out of range", index);
    else
      result = PyUnicode_FromString(names[index]);
  } else {
    result = PyList_New(count);
    for (i = 0; result && i < count; i++) {
      PyObject *name = PyUnicode_FromString(names[i]);
      if (!name) {
        Py_CLEAR(result);
        break;
      }
      PyList_SET_ITEM(result, i, name);
    }
  }
  SDDS_FreeStringArray(names, count);
  SDDS_Free(names);
  return result;
}

static PyObject* sddsdata_GetColumnNameFromIndex( PyObject* self, PyObject* args )
{
  return get_names(args, SDDS_GetColumnNames, 1);
}

static PyObject* sddsdata_GetColumnNames( PyObject* self, PyObject* args )
{
  return get_names(args, SDDS_GetColumnNames, 0);
}

static PyObject* sddsdata_GetArrayNameFromIndex( PyObject* self, PyObject* args )
{
  return get_names(args, SDDS_GetArrayNames, 1);
}

static PyObject* sddsdata_GetArrayNames( PyObject* self, PyObject* args )
{
  return get_names(args, SDDS_GetArrayNames, 0);
}

static PyObject* sddsdata_GetParameterNameFromIndex( PyObject* self, PyObject* args )
{
  return get_names(args, SDDS_GetParameterNames, 1);
}

static PyObject* sddsdata_GetParameterNames( PyObject* self, PyObject* args )
{
  return get_names(args, SDDS_GetParameterNames, 0);
}

/* Resolve the same name-or-index argument for all getters and setters. */
typedef int32_t (*FieldLookup)(SDDS_DATASET *, char *);

static int32_t field_index(SDDS_DATASET *dataset, PyObject *key, int32_t count, FieldLookup lookup)
{
  long index;
  if (PyUnicode_Check(key)) {
    const char *name = python_text(key);
    if (!name)
      return -1;
    index = lookup(dataset, (char *)name);
    if (index < 0) {
      PyErr_SetObject(PyExc_KeyError, key);
      return -1;
    }
  } else {
    if (!PyIndex_Check(key)) {
      PyErr_SetString(PyExc_TypeError, "Expected an SDDS field name or integer index");
      return -1;
    }
    index = PyLong_AsLong(key);
    if (PyErr_Occurred())
      return -1;
  }
  if (index < 0 || index >= count) {
    PyErr_Format(PyExc_IndexError, "SDDS field index %ld out of range", index);
    return -1;
  }
  return (int32_t)index;
}

/* Use SDDS_PASS_BY_REFERENCE for scalars so the same checked conversions
 * work for parameters, row values, array elements and column values. */
typedef union {
  int16_t i16;
  uint16_t u16;
  int32_t i32;
  uint32_t u32;
  int64_t i64;
  uint64_t u64;
  float f;
  double d;
  long double ld;
  char c;
  const char *s;
} SDDS_SCALAR;

static int convert_value(PyObject *value, int32_t type, const SDDS_ENUM_DEFINITION *mapping, void *out)
{
  long long signed_value;
  unsigned long long unsigned_value;
  PyObject *integer;
  const char *text;
  Py_UCS4 character;
  int32_t code;

  switch (type) {
  case SDDS_ENUM:
    if (PyUnicode_Check(value)) {
      text = python_text(value);
      if (!text)
        return 0;
      if (!SDDS_EnumLabelToCode(mapping, text, &code)) {
        PyErr_Format(PyExc_ValueError, "Unknown SDDS enum label %R", value);
        return 0;
      }
      *(int32_t *)out = code;
      return 1;
    }
    /* Integer enum codes share the signed 32-bit conversion below. */
    /* fall through */
  case SDDS_SHORT:
  case SDDS_LONG:
  case SDDS_LONG64:
    if (!PyIndex_Check(value)) {
      PyErr_SetString(PyExc_TypeError, "Expected an integer SDDS value");
      return 0;
    }
    signed_value = PyLong_AsLongLong(value);
    if (PyErr_Occurred())
      return 0;
    if (type == SDDS_LONG64) {
      *(int64_t *)out = signed_value;
    } else if (type == SDDS_SHORT) {
      if (signed_value < INT16_MIN || signed_value > INT16_MAX)
        goto overflow;
      *(int16_t *)out = (int16_t)signed_value;
    } else {
      if (signed_value < INT32_MIN || signed_value > INT32_MAX)
        goto overflow;
      code = (int32_t)signed_value;
      if (type == SDDS_ENUM && !SDDS_EnumCodeToLabel(mapping, code)) {
        PyErr_Format(PyExc_ValueError, "Unmapped SDDS enum code %d", code);
        return 0;
      }
      *(int32_t *)out = code;
    }
    return 1;
  case SDDS_USHORT:
  case SDDS_ULONG:
  case SDDS_ULONG64:
    integer = PyNumber_Index(value);
    if (!integer)
      return 0;
    unsigned_value = PyLong_AsUnsignedLongLong(integer);
    Py_DECREF(integer);
    if (PyErr_Occurred())
      return 0;
    if (type == SDDS_ULONG64) {
      *(uint64_t *)out = unsigned_value;
    } else if (type == SDDS_USHORT) {
      if (unsigned_value > UINT16_MAX)
        goto overflow;
      *(uint16_t *)out = (uint16_t)unsigned_value;
    } else {
      if (unsigned_value > UINT32_MAX)
        goto overflow;
      *(uint32_t *)out = (uint32_t)unsigned_value;
    }
    return 1;
  case SDDS_FLOAT: {
    double number = PyFloat_AsDouble(value);
    if (PyErr_Occurred())
      return 0;
    if (Py_IS_FINITE(number) && (fabs(number) > FLT_MAX || (number != 0 && (float)number == 0))) {
      PyErr_SetString(PyExc_OverflowError, "Number out of range for SDDS_FLOAT");
      return 0;
    }
    *(float *)out = (float)number;
    return 1;
  }
  case SDDS_DOUBLE:
    *(double *)out = PyFloat_AsDouble(value);
    return !PyErr_Occurred();
  case SDDS_LONGDOUBLE:
    *(long double *)out = PyFloat_AsDouble(value);
    return !PyErr_Occurred();
  case SDDS_CHARACTER:
    if (!PyUnicode_Check(value) || PyUnicode_GetLength(value) != 1 ||
        (character = PyUnicode_ReadChar(value, 0)) > 255) {
      PyErr_SetString(PyExc_ValueError, "SDDS character requires a single byte-sized character");
      return 0;
    }
    *(unsigned char *)out = (unsigned char)character;
    return 1;
  case SDDS_STRING:
    /* The SDDS setter copies the UTF-8 bytes while the argument is alive. */
    text = python_text(value);
    if (!text)
      return 0;
    *(const char **)out = text;
    return 1;
  default:
    PyErr_Format(PyExc_TypeError, "Unsupported SDDS type %d", type);
    return 0;
  }
overflow:
  PyErr_Format(PyExc_OverflowError, "Integer %R is out of range for SDDS type %d", value, type);
  return 0;
}

/* Report malformed or out-of-range fixed numbers at definition time,
 * even when no page data will be supplied. */
static int check_fixed_number(int32_t type, const char *text)
{
  if (SDDS_INTEGER_TYPE(type)) {
    SDDS_SCALAR scalar;
    PyObject *integer;
    int valid;
    /* Python accepts digit separators, but the SDDS integer grammar excludes them. */
    if (strchr(text, '_')) {
      PyErr_SetString(PyExc_ValueError, "Invalid fixed SDDS integer");
      return 0;
    }
    integer = PyLong_FromString(text, NULL, 10);
    if (!integer)
      return 0;
    valid = convert_value(integer, type, NULL, &scalar);
    Py_DECREF(integer);
    return valid;
  } else {
    char *end;
    long double number;
    errno = 0;
    if (type == SDDS_FLOAT)
      number = strtof(text, &end);
    else if (type == SDDS_DOUBLE)
      number = strtod(text, &end);
    else
      number = strtold(text, &end);
    if (errno == ERANGE && (!isfinite(number) || number == 0)) {
      PyErr_SetString(PyExc_OverflowError, "Fixed SDDS floating-point value out of range");
      return 0;
    }
    if (end == text || end[strspn(end, " \t\r\n\f\v")]) {
      PyErr_SetString(PyExc_ValueError, "Invalid fixed SDDS floating-point value");
      return 0;
    }
    return 1;
  }
}

/* Callers snapshot sequences as tuples so __index__ and __float__ callbacks
 * cannot change the length or replace later elements during conversion. */
static void *convert_values(PyObject *values, int32_t type, const SDDS_ENUM_DEFINITION *mapping)
{
  Py_ssize_t i, count = PyTuple_GET_SIZE(values);
  int32_t size = SDDS_GetTypeSize(type);
  char *data;
  if (size <= 0) {
    PyErr_Format(PyExc_TypeError, "Unsupported SDDS type %d", type);
    return NULL;
  }
  data = PyMem_Calloc(count ? (size_t)count : 1, (size_t)size);
  if (!data) {
    PyErr_NoMemory();
    return NULL;
  }
  for (i = 0; i < count; i++) {
    if (!convert_value(PyTuple_GET_ITEM(values, i), type, mapping, data + i * size)) {
      PyMem_Free(data);
      return NULL;
    }
  }
  return data;
}

/* Fixed parameters appear only in the header. Compare the converted value
 * to what the toolkit will read, including escapes and numeric enum codes. */
static int check_fixed_parameter(SDDS_DATASET *dataset, PARAMETER_DEFINITION *d, SDDS_SCALAR *data)
{
  SDDS_SCALAR fixed;
  int matches;
  if (!SDDS_GetFixedValueParameter(dataset, d->name, &fixed)) {
    PyErr_Format(PyExc_ValueError, "Cannot decode fixed value for SDDS parameter '%s'", d->name);
    return 0;
  }
  switch (d->type) {
  case SDDS_STRING:
    matches = strcmp(fixed.s, data->s) == 0;
    SDDS_Free((void *)fixed.s);
    break;
  case SDDS_FLOAT:
    matches = fixed.f == data->f || (isnan(fixed.f) && isnan(data->f));
    break;
  case SDDS_DOUBLE:
    matches = fixed.d == data->d || (isnan(fixed.d) && isnan(data->d));
    break;
  case SDDS_LONGDOUBLE:
    /* GetParameter returns a Python double. Accept that representation on
     * a round trip and keep the full header precision in the dataset. */
    matches = (double)fixed.ld == (double)data->ld || (isnan(fixed.ld) && isnan(data->ld));
    break;
  default:
    /* The remaining types are fixed-width integers, enum codes and bytes. */
    matches = memcmp(&fixed, data, SDDS_GetTypeSize(d->type)) == 0;
    break;
  }
  if (!matches) {
    PyErr_Format(PyExc_ValueError, "Value conflicts with fixed SDDS parameter '%s'", d->name);
    return 0;
  }
  if (SDDS_FLOATING_TYPE(d->type))
    *data = fixed;
  return 1;
}

/** @brief Set a parameter by name or by zero-based index. */
static PyObject* sddsdata_SetParameter( PyObject* self, PyObject* args )
{
  long fileIndex;
  PyObject *key, *value;
  int32_t index;
  SDDS_DATASET *dataset;
  PARAMETER_DEFINITION *d;
  SDDS_SCALAR data;
  if (!PyArg_ParseTuple(args, "O&OO", parse_dataset_index, &fileIndex, &key, &value))
    return NULL;
  dataset = &dataset_f[fileIndex];
  index = field_index(dataset, key, dataset->layout.n_parameters, SDDS_GetParameterIndex);
  if (index < 0)
    return NULL;
  if (!dataset->parameter)
    return PyErr_Format(PyExc_RuntimeError, "Start an SDDS page before setting parameters");
  d = &dataset->layout.parameter_definition[index];
  if (!convert_value(value, d->type, d->enum_definition, &data))
    return NULL;
  if (d->fixed_value && !check_fixed_parameter(dataset, d, &data))
    return NULL;
  return PyLong_FromLong(SDDS_SetParameters(dataset, SDDS_SET_BY_INDEX | SDDS_PASS_BY_REFERENCE,
                                            index, (void *)&data, -1));
}

/** @brief Set a flat array, checking its shape before SDDS copies the data. */
static PyObject* sddsdata_SetArray( PyObject* self, PyObject* args )
{
  long fileIndex, length;
  PyObject *key, *values, *shape, *result = NULL;
  int32_t i, index, elements = 1, *dimensions;
  SDDS_DATASET *dataset;
  ARRAY_DEFINITION *d;
  void *data;

  if (!PyArg_ParseTuple(args, "O&OOO", parse_dataset_index, &fileIndex, &key, &values, &shape))
    return NULL;
  dataset = &dataset_f[fileIndex];
  index = field_index(dataset, key, dataset->layout.n_arrays, SDDS_GetArrayIndex);
  if (index < 0)
    return NULL;
  d = &dataset->layout.array_definition[index];
  shape = PySequence_Tuple(shape);
  if (!shape)
    return NULL;
  if (d->dimensions <= 0 || PyTuple_GET_SIZE(shape) != d->dimensions) {
    Py_DECREF(shape);
    return PyErr_Format(PyExc_ValueError, "Expected %d array dimensions", d->dimensions);
  }
  dimensions = PyMem_Calloc(d->dimensions, sizeof(*dimensions));
  if (!dimensions) {
    Py_DECREF(shape);
    return PyErr_NoMemory();
  }
  values = PySequence_Tuple(values);
  if (!values)
    goto done;
  for (i = 0; i < d->dimensions; i++) {
    if (!PyIndex_Check(PyTuple_GET_ITEM(shape, i))) {
      PyErr_SetString(PyExc_TypeError, "SDDS array dimensions must be integers");
      goto done;
    }
    length = PyLong_AsLong(PyTuple_GET_ITEM(shape, i));
    if (PyErr_Occurred())
      goto done;
    if (length < 0 || length > INT32_MAX || (length && elements > INT32_MAX / length)) {
      PyErr_SetString(PyExc_ValueError, "Invalid or oversized SDDS array dimensions");
      goto done;
    }
    dimensions[i] = (int32_t)length;
    elements *= dimensions[i];
  }
  if (PyTuple_GET_SIZE(values) != elements) {
    PyErr_Format(PyExc_ValueError, "Array shape requires %d values, got %zd",
                 elements, PyTuple_GET_SIZE(values));
  } else if ((data = convert_values(values, d->type, d->enum_definition))) {
    result = PyLong_FromLong(SDDS_SetArray(dataset, d->name, SDDS_CONTIGUOUS_DATA, data, dimensions));
    PyMem_Free(data);
  }
done:
  Py_XDECREF(values);
  PyMem_Free(dimensions);
  Py_DECREF(shape);
  return result;
}

/** @brief Set a column from a sequence of values. */
static PyObject* sddsdata_SetColumn( PyObject* self, PyObject* args )
{
  long fileIndex;
  PyObject *key, *values, *result = NULL;
  SDDS_DATASET *dataset;
  COLUMN_DEFINITION *d;
  int32_t index;
  void *data;
  if (!PyArg_ParseTuple(args, "O&OO", parse_dataset_index, &fileIndex, &key, &values))
    return NULL;
  dataset = &dataset_f[fileIndex];
  index = field_index(dataset, key, dataset->layout.n_columns, SDDS_GetColumnIndex);
  if (index < 0)
    return NULL;
  d = &dataset->layout.column_definition[index];
  values = PySequence_Tuple(values);
  if (!values)
    return NULL;
  data = convert_values(values, d->type, d->enum_definition);
  if (data) {
    result = PyLong_FromLong(SDDS_SetColumn(dataset, SDDS_SET_BY_INDEX, data,
                                           PyTuple_GET_SIZE(values), index));
    PyMem_Free(data);
  }
  Py_DECREF(values);
  return result;
}

/** @brief Set column/value pairs in one row. */
static PyObject* sddsdata_SetRowValues( PyObject* self, PyObject* args )
{
  long fileIndex;
  long long row;
  PyObject *values, *result = NULL;
  Py_ssize_t i, count;
  int32_t index;
  SDDS_DATASET *dataset;
  COLUMN_DEFINITION *d;
  struct {
    int32_t index;
    SDDS_SCALAR data;
  } *cells = NULL;
  if (!PyArg_ParseTuple(args, "O&LO", parse_dataset_index, &fileIndex, &row, &values))
    return NULL;
  dataset = &dataset_f[fileIndex];
  if (row < 0 || row < dataset->first_row_in_mem)
    return PyErr_Format(PyExc_IndexError, "SDDS row number precedes the current table");
  /* Keep borrowed UTF-8 pointers alive through all conversions, even when a
   * later value's __index__ or __float__ modifies the original list. */
  values = PySequence_Tuple(values);
  if (!values)
    return NULL;
  count = PyTuple_GET_SIZE(values);
  if (count % 2) {
    PyErr_SetString(PyExc_ValueError, "Expected a value for each column");
    goto done;
  }
  /* Validate the entire request before modifying any cells or the row count. */
  count /= 2;
  if (count && !(cells = PyMem_Calloc((size_t)count, sizeof(*cells)))) {
    PyErr_NoMemory();
    goto done;
  }
  for (i = 0; i < count; i++) {
    index = field_index(dataset, PyTuple_GET_ITEM(values, 2 * i), dataset->layout.n_columns,
                        SDDS_GetColumnIndex);
    if (index < 0)
      goto done;
    cells[i].index = index;
    d = &dataset->layout.column_definition[index];
    if (!convert_value(PyTuple_GET_ITEM(values, 2 * i + 1), d->type, d->enum_definition, &cells[i].data))
      goto done;
  }
  for (i = 0; i < count; i++) {
    if (!SDDS_SetRowValues(dataset, SDDS_SET_BY_INDEX | SDDS_PASS_BY_REFERENCE, row,
                           cells[i].index, (void *)&cells[i].data, -1)) {
      result = PyLong_FromLong(0);
      goto done;
    }
  }
  result = PyLong_FromLong(1);
done:
  PyMem_Free(cells);
  Py_DECREF(values);
  return result;
}

static PyObject *python_value(int32_t type, const void *data, Py_ssize_t i)
{
  switch (type) {
  case SDDS_SHORT:
    return PyLong_FromLong(((const int16_t *)data)[i]);
  case SDDS_USHORT:
    return PyLong_FromLong(((const uint16_t *)data)[i]);
  case SDDS_ENUM:
  case SDDS_LONG:
    return PyLong_FromLong(((const int32_t *)data)[i]);
  case SDDS_ULONG:
    return PyLong_FromUnsignedLong(((const uint32_t *)data)[i]);
  case SDDS_LONG64:
    return PyLong_FromLongLong(((const int64_t *)data)[i]);
  case SDDS_ULONG64:
    return PyLong_FromUnsignedLongLong(((const uint64_t *)data)[i]);
  case SDDS_FLOAT:
    return PyFloat_FromDouble(((const float *)data)[i]);
  case SDDS_DOUBLE:
    return PyFloat_FromDouble(((const double *)data)[i]);
  case SDDS_LONGDOUBLE: {
    long double value = ((const long double *)data)[i];
    if (isfinite(value) && (fabsl(value) > DBL_MAX || (value != 0 && (double)value == 0)))
      return PyErr_Format(PyExc_OverflowError, "SDDS_LONGDOUBLE value exceeds Python float range");
    return PyFloat_FromDouble((double)value);
  }
  case SDDS_CHARACTER:
    return PyUnicode_FromOrdinal(((const unsigned char *)data)[i]);
  case SDDS_STRING:
    return PyUnicode_FromString(text_or_empty(((char *const *)data)[i]));
  default:
    return PyErr_Format(PyExc_TypeError, "Unsupported SDDS type %d", type);
  }
}

/* Diagnose embedded NULs before writing the header, including with older
 * SDDS libraries that return only the prefix. A single zero escape
 * represents an empty fixed string. */
static int fixed_string_has_nul(const char *text)
{
  const char *p = text;
  if (!strcmp(text, "\\0") || !strcmp(text, "\\00") || !strcmp(text, "\\000"))
    return 0;
  while ((p = strchr(p, '\\')) && p[1]) {
    /* One escape consumes at most three digits. Let the toolkit interpret
     * the byte, including numeric escapes that wrap to zero. */
    char escape[5];
    strncpy(escape, p, sizeof(escape) - 1);
    escape[sizeof(escape) - 1] = 0;
    SDDS_InterpretEscapes(escape);
    if (!escape[0])
      return 1;
    p += 2;  /* Skip both bytes of a literal escaped backslash. */
  }
  return 0;
}

/* Header-only validation cannot catch a fixed value that decodes to
 * invalid UTF-8 or a long double that cannot be returned to Python. Use
 * the same conversions as the reader, even when page values are omitted. */
static int validate_fixed_values(SDDS_DATASET *dataset)
{
  int32_t i;
  for (i = 0; i < dataset->layout.n_parameters; i++) {
    PARAMETER_DEFINITION *d = &dataset->layout.parameter_definition[i];
    SDDS_SCALAR fixed;
    PyObject *value;
    if (!d->fixed_value || (d->type != SDDS_STRING && d->type != SDDS_LONGDOUBLE))
      continue;
    if (d->type == SDDS_STRING && fixed_string_has_nul(d->fixed_value)) {
      PyErr_Format(PyExc_ValueError, "Fixed SDDS string '%s' contains an escaped NUL", d->name);
      return 0;
    }
    if (!SDDS_GetFixedValueParameter(dataset, d->name, &fixed)) {
      PyErr_Format(PyExc_ValueError, "Cannot decode fixed value for SDDS parameter '%s'", d->name);
      return 0;
    }
    value = python_value(d->type, &fixed, 0);
    if (d->type == SDDS_STRING)
      SDDS_Free((void *)fixed.s);
    if (!value)
      return 0;
    Py_DECREF(value);
  }
  return 1;
}

static PyObject *python_values(int32_t type, const void *data, int64_t count)
{
  Py_ssize_t i;
  PyObject *result, *value;
  if (count < 0 || count > PY_SSIZE_T_MAX || (count && !data))
    return PyErr_Format(PyExc_RuntimeError, "Invalid or missing SDDS data");
  result = PyList_New((Py_ssize_t)count);
  if (!result)
    return NULL;
  for (i = 0; i < count; i++) {
    value = python_value(type, data, i);
    if (!value) {
      Py_DECREF(result);
      return NULL;
    }
    PyList_SET_ITEM(result, i, value);
  }
  return result;
}

/** @brief Return selected rows of a column. Enum data uses signed codes. */
static PyObject* sddsdata_GetColumn( PyObject* self, PyObject* args )
{
  long fileIndex;
  PyObject *key, *result;
  int32_t index;
  int64_t rows;
  SDDS_DATASET *dataset;
  COLUMN_DEFINITION *d;
  void *data;
  if (!PyArg_ParseTuple(args, "O&O", parse_dataset_index, &fileIndex, &key))
    return NULL;
  dataset = &dataset_f[fileIndex];
  index = field_index(dataset, key, dataset->layout.n_columns, SDDS_GetColumnIndex);
  if (index < 0)
    return NULL;
  d = &dataset->layout.column_definition[index];
  rows = SDDS_CountRowsOfInterest(dataset);
  if (!rows)
    return PyList_New(0);
  if (rows < 0 || !(data = SDDS_GetColumn(dataset, d->name)))
    return PyErr_Format(PyExc_RuntimeError, "Unable to read SDDS column '%s'", d->name);
  result = python_values(d->type, data, rows);
  if (d->type == SDDS_STRING)
    SDDS_FreeStringArray(data, rows);
  SDDS_Free(data);
  return result;
}

/* Borrow the current page only while copying values to the Python list.
 * SDDS_GetArray would copy all data and rebuild the dictionary twice. */
static PyObject *get_array(PyObject *args, int dimensions)
{
  long fileIndex;
  PyObject *key;
  int32_t index;
  SDDS_DATASET *dataset;
  SDDS_ARRAY *array;
  ARRAY_DEFINITION *d;
  if (!PyArg_ParseTuple(args, "O&O", parse_dataset_index, &fileIndex, &key))
    return NULL;
  dataset = &dataset_f[fileIndex];
  index = field_index(dataset, key, dataset->layout.n_arrays, SDDS_GetArrayIndex);
  if (index < 0)
    return NULL;
  if (!dataset->array)
    return PyErr_Format(PyExc_RuntimeError, "No SDDS array page read");
  d = &dataset->layout.array_definition[index];
  array = &dataset->array[index];
  if (dimensions)
    return python_values(SDDS_LONG, array->dimension, d->dimensions);
  return python_values(d->type, array->data, array->elements);
}

static PyObject* sddsdata_GetArray( PyObject* self, PyObject* args )
{
  return get_array(args, 0);
}

static PyObject* sddsdata_GetArrayDimensions( PyObject* self, PyObject* args )
{
  return get_array(args, 1);
}

/** @brief Return the parameter value from the current page. */
static PyObject* sddsdata_GetParameter( PyObject* self, PyObject* args )
{
  long fileIndex;
  PyObject *key;
  int32_t index;
  SDDS_DATASET *dataset;
  if (!PyArg_ParseTuple(args, "O&O", parse_dataset_index, &fileIndex, &key))
    return NULL;
  dataset = &dataset_f[fileIndex];
  index = field_index(dataset, key, dataset->layout.n_parameters, SDDS_GetParameterIndex);
  if (index < 0)
    return NULL;
  if (!dataset->parameter || !dataset->parameter[index])
    return PyErr_Format(PyExc_RuntimeError, "No SDDS parameter page read");
  return python_value(dataset->layout.parameter_definition[index].type, dataset->parameter[index], 0);
}

/**
 * @brief Retrieves the data mode of a dataset.
 *
 * @param self Python object (unused).
 * @param args Python tuple containing:
 *        - fileIndex: Index of the dataset file.
 * 
 * @return PyObject*:
 *         - Data mode of the dataset.
 */
static PyObject* sddsdata_GetMode( PyObject* self, PyObject* args ) 
{
  long fileIndex;
  if (!PyArg_ParseTuple(args, "O&", parse_dataset_index, &fileIndex)) {
    return 0;
  }
  return PyLong_FromLong(dataset_f[fileIndex].layout.data_mode.mode);
}

struct module_state {
    PyObject *error;
};

#if PY_MAJOR_VERSION >= 3
#define GETSTATE(m) ((struct module_state*)PyModule_GetState(m))
#else
#define GETSTATE(m) (&_state)
static struct module_state _state;
#endif

static PyMethodDef sddsdata_methods[] = {
  { "IsDatasetOpen", sddsdata_IsDatasetOpen, METH_VARARGS, "Return whether the SDDS dataset index is in use." },
  { "InitializeInput", sddsdata_InitializeInput, METH_VARARGS },
  { "InitializeAppend", sddsdata_InitializeAppend, METH_VARARGS },
  { "InitializeAppendToPage", sddsdata_InitializeAppendToPage, METH_VARARGS },
  { "InitializeOutput", sddsdata_InitializeOutput, METH_VARARGS },
  { "SetColumnMajorOrder", sddsdata_SetColumnMajorOrder, METH_VARARGS },
  { "SetRowMajorOrder", sddsdata_SetRowMajorOrder, METH_VARARGS },
  { "SetFixedRowCountMode", sddsdata_SetFixedRowCountMode, METH_VARARGS },
  { "EnableFSync", sddsdata_EnableFSync, METH_VARARGS },
  { "DisableFSync", sddsdata_DisableFSync, METH_VARARGS },
  { "Terminate", sddsdata_Terminate, METH_VARARGS },
  { "SetTerminateMode", sddsdata_SetTerminateMode, METH_VARARGS },
  { "ParseEnumValues", sddsdata_ParseEnumValues, METH_VARARGS, "Parse enum_values into a dictionary of integer codes and labels." },
  { "DefineParameter", sddsdata_DefineParameter, METH_VARARGS },
  { "DefineArray", sddsdata_DefineArray, METH_VARARGS },
  { "DefineColumn", sddsdata_DefineColumn, METH_VARARGS },
  { "IsValidName", sddsdata_IsValidName, METH_VARARGS },
  { "SetNameValidityFlags", sddsdata_SetNameValidityFlags, METH_VARARGS },
  { "DefineSimpleColumn", sddsdata_DefineSimpleColumn, METH_VARARGS },
  { "DefineSimpleArray", sddsdata_DefineSimpleArray, METH_VARARGS },
  { "DefineSimpleParameter", sddsdata_DefineSimpleParameter, METH_VARARGS },
  { "WriteLayout", sddsdata_WriteLayout, METH_VARARGS },
  { "EraseData", sddsdata_EraseData, METH_VARARGS },
  { "ProcessColumnString", sddsdata_ProcessColumnString, METH_VARARGS },
  { "ProcessArrayString", sddsdata_ProcessArrayString, METH_VARARGS },
  { "ProcessParameterString", sddsdata_ProcessParameterString, METH_VARARGS },
  { "InitializeCopy", sddsdata_InitializeCopy, METH_VARARGS },
  { "CopyLayout", sddsdata_CopyLayout, METH_VARARGS },
  { "AppendLayout", sddsdata_AppendLayout, METH_VARARGS },
  { "CopyPage", sddsdata_CopyPage, METH_VARARGS },
  { "CopyParameters", sddsdata_CopyParameters, METH_VARARGS },
  { "CopyArrays", sddsdata_CopyArrays, METH_VARARGS },
  { "CopyColumns", sddsdata_CopyColumns, METH_VARARGS },
  { "CopyRow", sddsdata_CopyRow, METH_VARARGS },
  { "CopyRowDirect", sddsdata_CopyRowDirect, METH_VARARGS },
  { "CopyAdditionalRows", sddsdata_CopyAdditionalRows, METH_VARARGS },
  { "DeferSavingLayout", sddsdata_DeferSavingLayout, METH_VARARGS },
  { "SaveLayout", sddsdata_SaveLayout, METH_VARARGS },
  { "RestoreLayout", sddsdata_RestoreLayout, METH_VARARGS },
  { "StartPage", sddsdata_StartPage, METH_VARARGS },
  { "ClearPage", sddsdata_ClearPage, METH_VARARGS },
  { "LengthenTable", sddsdata_LengthenTable, METH_VARARGS },
  { "WritePage", sddsdata_WritePage, METH_VARARGS },
  { "UpdatePage", sddsdata_UpdatePage, METH_VARARGS },
  { "InitHeaderlessInput", sddsdata_InitHeaderlessInput, METH_VARARGS },
  { "ReadPage", sddsdata_ReadPage, METH_VARARGS },
  { "ReadPageSparse", sddsdata_ReadPageSparse, METH_VARARGS },
  { "ReadPageLastRows", sddsdata_ReadPageLastRows, METH_VARARGS },
  { "RowCount", sddsdata_RowCount, METH_VARARGS },
  { "SetColumnFlags", sddsdata_SetColumnFlags, METH_VARARGS },
  { "SetRowFlags", sddsdata_SetRowFlags, METH_VARARGS },
  { "GetRowFlag", sddsdata_GetRowFlag, METH_VARARGS },
  { "DeleteColumn", sddsdata_DeleteColumn, METH_VARARGS },
  { "DeleteParameter", sddsdata_DeleteParameter, METH_VARARGS },
  { "DeleteUnsetColumns", sddsdata_DeleteUnsetColumns, METH_VARARGS },
  { "DeleteUnsetRows", sddsdata_DeleteUnsetRows, METH_VARARGS },
  { "ColumnCount", sddsdata_ColumnCount, METH_VARARGS },
  { "ArrayCount", sddsdata_ArrayCount, METH_VARARGS },
  { "ParameterCount", sddsdata_ParameterCount, METH_VARARGS },
  { "GetDescription", sddsdata_GetDescription, METH_VARARGS },
  { "GetDescriptionText", sddsdata_GetDescriptionText, METH_VARARGS },
  { "GetDescriptionContents", sddsdata_GetDescriptionContents, METH_VARARGS },
  { "GetErrorMessages", sddsdata_GetErrorMessages, METH_NOARGS, "Return SDDS error messages without clearing them." },
  { "NumberOfErrors", sddsdata_NumberOfErrors, METH_VARARGS },
  { "ClearErrors", sddsdata_ClearErrors, METH_VARARGS },
  { "SetError", sddsdata_SetError, METH_VARARGS },
  { "Bomb", sddsdata_Bomb, METH_VARARGS },
  { "Warning", sddsdata_Warning, METH_VARARGS },
  { "RegisterProgramName", sddsdata_RegisterProgramName, METH_VARARGS },
  { "PrintErrors", sddsdata_PrintErrors, METH_VARARGS },
  { "TransferColumnDefinition", sddsdata_TransferColumnDefinition, METH_VARARGS },
  { "TransferArrayDefinition", sddsdata_TransferArrayDefinition, METH_VARARGS },
  { "TransferParameterDefinition", sddsdata_TransferParameterDefinition, METH_VARARGS },
  { "DefineColumnLikeParameter", sddsdata_DefineColumnLikeParameter, METH_VARARGS },
  { "DefineParameterLikeColumn", sddsdata_DefineParameterLikeColumn, METH_VARARGS },
  { "TransferAllColumnDefinitions", sddsdata_TransferAllColumnDefinitions, METH_VARARGS },
  { "TransferAllArrayDefinitions", sddsdata_TransferAllArrayDefinitions, METH_VARARGS },
  { "TransferAllParameterDefinitions", sddsdata_TransferAllParameterDefinitions, METH_VARARGS },
  { "GetColumnIndex", sddsdata_GetColumnIndex, METH_VARARGS },
  { "GetArrayIndex", sddsdata_GetArrayIndex, METH_VARARGS },
  { "GetParameterIndex", sddsdata_GetParameterIndex, METH_VARARGS },
  { "GetColumnType", sddsdata_GetColumnType, METH_VARARGS },
  { "GetArrayType", sddsdata_GetArrayType, METH_VARARGS },
  { "GetNamedColumnType", sddsdata_GetNamedColumnType, METH_VARARGS },
  { "GetNamedArrayType", sddsdata_GetNamedArrayType, METH_VARARGS },
  { "GetColumnDefinition", sddsdata_GetColumnDefinition, METH_VARARGS },
  { "GetArrayDefinition", sddsdata_GetArrayDefinition, METH_VARARGS },
  { "GetParameterType", sddsdata_GetParameterType, METH_VARARGS },
  { "GetNamedParameterType", sddsdata_GetNamedParameterType, METH_VARARGS },
  { "GetParameterDefinition", sddsdata_GetParameterDefinition, METH_VARARGS },
  { "GetTypeSize", sddsdata_GetTypeSize, METH_VARARGS },
  { "GetTypeName", sddsdata_GetTypeName, METH_VARARGS },
  { "IdentifyType", sddsdata_IdentifyType, METH_VARARGS },
  { "CheckColumn", sddsdata_CheckColumn, METH_VARARGS },
  { "CheckArray", sddsdata_CheckArray, METH_VARARGS },
  { "CheckParameter", sddsdata_CheckParameter, METH_VARARGS },
  { "HasWhitespace", sddsdata_HasWhitespace, METH_VARARGS },
  { "StringIsBlank", sddsdata_StringIsBlank, METH_VARARGS },
  { "ApplyFactorToParameter", sddsdata_ApplyFactorToParameter, METH_VARARGS },
  { "ApplyFactorToColumn", sddsdata_ApplyFactorToColumn, METH_VARARGS },
  { "DeleteParameterFixedValues", sddsdata_DeleteParameterFixedValues, METH_VARARGS },
  { "SetDataMode", sddsdata_SetDataMode, METH_VARARGS },
  { "CheckDataset", sddsdata_CheckDataset, METH_VARARGS },
  { "SetAutoCheckMode", sddsdata_SetAutoCheckMode, METH_VARARGS },
  { "GetColumnNameFromIndex", sddsdata_GetColumnNameFromIndex, METH_VARARGS },
  { "GetColumnNames", sddsdata_GetColumnNames, METH_VARARGS },
  { "GetArrayNameFromIndex", sddsdata_GetArrayNameFromIndex, METH_VARARGS },
  { "GetArrayNames", sddsdata_GetArrayNames, METH_VARARGS },
  { "GetParameterNameFromIndex", sddsdata_GetParameterNameFromIndex, METH_VARARGS },
  { "GetParameterNames", sddsdata_GetParameterNames, METH_VARARGS },
  { "SetParameter", sddsdata_SetParameter, METH_VARARGS },
  { "SetColumn", sddsdata_SetColumn, METH_VARARGS },
  { "SetArray", sddsdata_SetArray, METH_VARARGS },
  { "SetRowValues", sddsdata_SetRowValues, METH_VARARGS },
  { "GetColumn", sddsdata_GetColumn, METH_VARARGS },
  { "GetArray", sddsdata_GetArray, METH_VARARGS },
  { "GetArrayDimensions", sddsdata_GetArrayDimensions, METH_VARARGS },
  { "GetParameter", sddsdata_GetParameter, METH_VARARGS },
  { "GetMode", sddsdata_GetMode, METH_VARARGS },
  { NULL, NULL }
};

#if PY_MAJOR_VERSION >= 3
 #if defined(_WIN32)
  __declspec(dllexport) PyObject* PyInit_sddsdata(void);
 #endif
#else
 #if defined(_WIN32)
  __declspec(dllexport) void initsddsdata(void);
 #endif
#endif

#if PY_MAJOR_VERSION >= 3
static int sddsdata_traverse(PyObject *m, visitproc visit, void *arg) {
    Py_VISIT(GETSTATE(m)->error);
    return 0;
}
static int sddsdata_clear(PyObject *m) {
    Py_CLEAR(GETSTATE(m)->error);
    return 0;
}
static struct PyModuleDef moduledef = {
        PyModuleDef_HEAD_INIT,
        "sddsdata",
        NULL,
        sizeof(struct module_state),
        sddsdata_methods,
        NULL,
        sddsdata_traverse,
        sddsdata_clear,
        NULL
};
#define INITERROR return NULL
#else
#define INITERROR return
#endif

#if PY_MAJOR_VERSION >= 3
//PyObject * PyInit_sddsdata(void)
PyMODINIT_FUNC PyInit_sddsdata(void)
#else
void initsddsdata(void)
#endif
{
  struct module_state *st;
#if PY_MAJOR_VERSION >= 3
    PyObject *module = PyModule_Create(&moduledef);
#else
    PyObject *module = Py_InitModule( "sddsdata", sddsdata_methods );
#endif
    if (module == NULL)
        INITERROR;

    st = GETSTATE(module);

    st->error = PyErr_NewException("sddsdata.Error", NULL, NULL);
    if (st->error == NULL) {
        Py_DECREF(module);
        INITERROR;
    }

#if PY_MAJOR_VERSION >= 3
    return module;
#endif

}
