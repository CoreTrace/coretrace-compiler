#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Tells whether a program can miss the symbols that a build with ThinLTO no longer exports.

  lost_symbols.py --reference DIR --build DIR --modules DIR --include DIR --templates FILE
                  --out DIR [--tools DIR] [--jobs N]

A linker that optimizes may leave out of a library what every program that uses it compiles for
itself: the inline functions, the implicit instantiations of templates, the tables of virtual
functions of classes without a function to hold them. drop_in.py counts them, and tries programs;
this looks at each of them, for the programs that nobody tried:

  libraries  each symbol of --reference that --build has not: that the library alone has it, that
             it is data which programs write (two copies would be two states), or that one of the
             modules of the build wants it kept (llvm_pgo.sh symbols, in --modules), fails
  headers    every header of LLVM and Clang in --include, compiled alone, with all of its inline
             functions: what they ask of the libraries must still be there
  templates  what a program cannot compile for itself after all: the templates that these headers
             declare and none defines, as the plugin --templates (bench/clients/templates.cpp)
             tells. A lost symbol of one of them fails, unless it is private: a program that uses it
             finds it in the libraries of --reference, and not in those of --build

The command writes lost_symbols.json and lost_symbols.md in --out, and fails as said above.
"""

import argparse
import collections
import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

LIBRARIES = ("libLLVM.so.20.1", "libclang-cpp.so.20.1")
PROJECTS = ("llvm", "llvm-c", "clang", "clang-c", "polly")
# What each linker adds on its own.
OF_THE_LINKER = ("__bss_start", "_edata", "_end")
ACCESS = ("private", "protected", "public")
OPERATOR = re.compile(r"operator(?:<=>|<<=|<<(?=[<(])|<=|<|>>=|>>|>=|->\*|->|>|\(\)|\[\]| [^(<]+|"
                      r"[^\w\s(<]+)")
SECTION = re.compile(r"^ *\[ *(\d+)\] (\S+) +\S+ +\S+ +\S+ +\S+ +\S+ +(\S*)", re.M)
SYMBOL = re.compile(r"^ *\d+: \S+ +\S+ +(\S+) +(\S+) +\S+ +(\S+) +(\S+)$", re.M)


def output_of(command, **more):
    return subprocess.run(command, stdout=subprocess.PIPE, check=True, text=True, **more).stdout


def exported(tools, library):
    """{name: (type, binding, the section and its flags)} of what a library gives."""
    sections = {number: (name, flags) for number, name, flags in SECTION.findall(
        output_of([tools + "llvm-readelf", "-SW", library]))}
    return {name.split("@")[0]: (kind, binding, *sections.get(section, ("", "")))
            for kind, binding, section, name in SYMBOL.findall(
                output_of([tools + "llvm-readelf", "-W", "--dyn-syms", library]))
            if section not in ("UND", "ABS") and name.split("@")[0] not in OF_THE_LINKER}


def modules_of(path):
    """{name: what the modules that define it say, a set of flags}."""
    said = collections.defaultdict(set)
    for line in path.read_text().splitlines():
        _, flags, name = line.split(None, 2)
        said[name].add(flags)
    return said


def plain_name(text):
    """The name of a function as Clang gives that of its template: without the type it returns,
    its parameters and the arguments of the templates. None for one inside a function."""
    text = re.sub(r"\[abi:\w+\]", "", text)
    name, at = "", 0

    def end_of(at, opened, closed):
        depth = 0
        while at < len(text):
            found = OPERATOR.match(text, at)
            if found:
                at = found.end()
                continue
            # An arrow closes nothing.
            depth += (text[at] == opened) - (text[at] == closed and text[at - 1] != "-")
            at += 1
            if depth == 0:
                break
        return at

    while at < len(text):
        found = OPERATOR.match(text, at)
        if found:
            name += found[0]
            at = found.end()
        elif text.startswith("(anonymous namespace)", at):
            name += "(anonymous namespace)"
            at += 21
        elif text[at] == "<":
            at = end_of(at, "<", ">")
        elif text[at] == "(":
            at = end_of(at, "(", ")")
            if text.startswith("::", at):
                return None
            if at == len(text) or not re.match(r" [\w:(]", text[at:]) or \
                    re.match(r" (const|volatile|&|\()", text[at:]):
                return name
        elif text[at] == " ":
            name = ""
            at += 1
        elif text[at] in "*&" and not name:
            at += 1
        else:
            name += text[at]
            at += 1
    return name


def compare_libraries(options, problems):
    before = [exported(options.tools, os.path.join(options.reference, "lib", name))
              for name in LIBRARIES]
    after = [exported(options.tools, os.path.join(options.build, "lib", name))
             for name in LIBRARIES]
    facts, lost = {}, {}
    for library, old, new in zip(LIBRARIES, before, after):
        said = modules_of(Path(options.modules, library.split(".")[0] + ".txt"))
        gone = {name: old[name] for name in sorted(set(old) - set(new))}
        lost.update(gone)
        droppable = 0
        for name, (kind, binding, section, flags) in gone.items():
            if binding != "WEAK":
                problems.append("%s is gone, which only the library has" % name)
            elif kind != "FUNC" and "W" in flags and not section.startswith(".data.rel.ro"):
                problems.append("%s is gone, a state that two copies would not share" % name)
            if all("O" in flags for flags in said[name]):
                droppable += bool(said[name])
            else:
                problems.append("%s is gone, and a module wants it kept" % name)
        kinds = collections.Counter(
            "functions" if kind == "FUNC" else "vtables" if name.startswith("_ZTV") else
            "other data" for name, (kind, *_) in gone.items())
        facts[library] = {
            "exported": len(old), "lost": len(gone),
            **{kind: kinds[kind] for kind in ("functions", "vtables", "other data")},
            "said to be droppable": droppable,
            "in no module": sum(not said[name] for name in gone)}
    return facts, lost, {name for one in before for name in one}, {
        name for one in after for name in one}


def read_headers(options, given, kept, problems):
    """Compiles each header alone. What they ask of the reference, and the templates that they
    declare: {name: [whether one defines it, how far it can be reached]}."""
    include = Path(options.include)
    headers = sorted(str(path.relative_to(include)) for project in PROJECTS
                     for path in include.joinpath(project).rglob("*.h"))
    asked, templates, failed = {}, {}, []
    with tempfile.TemporaryDirectory() as scratch, ThreadPoolExecutor(options.jobs) as pool:
        def read(index):
            source = os.path.join(scratch, "%d.cpp" % index)
            Path(source).write_text('#include "%s"\n' % headers[index])
            ran = subprocess.run(
                [options.tools + "clang++", "-I", str(include), "-std=c++17", "-O0", "-w",
                 "-femit-all-decls", "-D_GNU_SOURCE", "-D__STDC_CONSTANT_MACROS",
                 "-D__STDC_FORMAT_MACROS", "-D__STDC_LIMIT_MACROS",
                 "-fplugin=" + options.templates, "-c", source, "-o", source + ".o"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace")
            if ran.returncode != 0:
                return None
            names = output_of([options.tools + "llvm-nm", "-P", "-u", source + ".o"])
            os.remove(source + ".o")
            return ({line.split(" ")[0] for line in names.splitlines()} & given,
                    set(ran.stdout.splitlines()))

        for header, found in zip(headers, pool.map(read, range(len(headers)))):
            if found is None:
                failed.append(header)
                continue
            for name in found[0]:
                asked.setdefault(name, header)
            for line in found[1]:
                state, access, name = line.split(" ", 2)
                known = templates.setdefault(name, [False, access])
                known[0] |= state == "defined"
                known[1] = max(known[1], access, key=ACCESS.index)
    for name in sorted(set(asked) - kept):
        problems.append("%s is gone, and %s asks for it" % (name, asked[name]))
    return {"read": len(headers) - len(failed), "not read": failed,
            "asked for": len(asked)}, templates


def compare_templates(options, lost, templates, problems):
    absent = {name: access for name, (defined, access) in templates.items() if not defined}
    functions = [name for name, (kind, *_) in lost.items() if kind == "FUNC"]
    names = output_of([options.tools + "llvm-cxxfilt"], input="".join(
        name + "\n" for name in functions)).splitlines()
    found = collections.defaultdict(list)
    for name in names:
        plain = plain_name(name)
        if plain in absent:
            found["%s %s" % (absent[plain], plain)].append(name)
    for name in sorted(found):
        if not name.startswith("private"):
            problems.append("%s is gone, and the headers only declare it: %s" % (
                name.split(" ", 1)[1], found[name][0]))
    return {"declared": len(templates), "lost": found, "never defined": sorted(
        "%s %s" % (access, name) for name, access in absent.items())}


def table_of(found, problems):
    columns = list(found["libraries"][LIBRARIES[0]])
    lines = ["| library | %s |" % " | ".join(columns), "|---" * (len(columns) + 1) + "|"]
    lines += ["| %s | %s |" % (library, " | ".join(str(facts[column]) for column in columns))
              for library, facts in found["libraries"].items()]
    headers, templates = found["headers"], found["templates"]
    lines += ["", "- headers compiled alone: %d, which ask the libraries for %d symbols; %d cannot "
              "be" % (headers["read"], headers["asked for"], len(headers["not read"])),
              "- functions of templates that they declare: %d, %d of which none defines; %d of these "
              "are lost" % (templates["declared"], len(templates["never defined"]),
                            len(templates["lost"])),
              *("  - %s: %s" % (name, names[0]) for name, names in templates["lost"].items()),
              "", *("**%s**" % problem for problem in problems[:40])]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("reference", "build", "modules", "include", "templates", "out"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--tools", default="/usr/lib/llvm-20/bin")
    parser.add_argument("--jobs", type=int, default=os.cpu_count())
    options = parser.parse_args()
    options.tools = os.path.join(options.tools, "")
    os.makedirs(options.out, exist_ok=True)
    problems = []
    libraries, lost, given, kept = compare_libraries(options, problems)
    headers, templates = read_headers(options, given, kept, problems)
    found = {"libraries": libraries, "headers": headers,
             "templates": compare_templates(options, lost, templates, problems)}
    Path(options.out, "lost_symbols.json").write_text(
        json.dumps(dict(found, problems=problems), indent=1))
    text = table_of(found, problems)
    Path(options.out, "lost_symbols.md").write_text(text)
    print(text)
    sys.exit(bool(problems))


if __name__ == "__main__":
    main()
