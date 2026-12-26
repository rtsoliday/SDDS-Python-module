#!/usr/bin/env tclsh
# Compatibility entry point. Use the same recipe generator as the Makefile.
if {[info exists env(PYTHON)]} {
    set python $env(PYTHON)
} elseif {$tcl_platform(platform) eq "windows"} {
    set python python.exe
} else {
    set python python3
}
exec $python [file join [file dirname [info script]] build.py] >@stdout 2>@stderr
