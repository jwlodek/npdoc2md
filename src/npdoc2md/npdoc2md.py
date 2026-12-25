"""Module for converting docstrings in Python files to markdown format.

This module defines the main functionality for the npdoc2md package, which includes:
- Classes for docstring elements (ModuleElement, ClassElement, FunctionDocstring)
- A helper func for converting docstring meta information to markdown tables
- The main func npdoc2md that orchestrates the conversion of docstrings to markdown
"""

# Some standard lib imports
import importlib
import inspect
import logging
import os
import re
import sys
from functools import cached_property
from pathlib import Path
from types import ModuleType
from typing import Protocol, TypeVar, runtime_checkable

# Import typing to use python3 typing features
from docstring_parser import (
    Docstring,
    DocstringDeprecated,
    DocstringMeta,
    DocstringParam,
    DocstringRaises,
    DocstringReturns,
    Style,
    parse,
)
from docstring_parser.common import DocstringExample

from .utils import (
    get_cls_and_func_defined_in_module,
    get_import_root,
    get_target_output_file_path,
    sanitize_signature,
)

logger = logging.getLogger("npdoc2md")


@runtime_checkable
class DocToMarkdownElementProtocol(Protocol):
    name: str
    docstring: Docstring
    signature: str | None
    level: int
    anchor: str


TableItem = DocstringMeta | DocToMarkdownElementProtocol

TableItemT = TypeVar("TableItemT", bound=TableItem)

_SINGULAR_NAMES = {"Classes": "Class"}


def _to_table_cell(value: object) -> str:
    """Make a value safe to use as a single markdown table cell."""
    text = " ".join(str(value).strip().splitlines())
    return re.sub(r"(?<!\\)\|", r"\\|", text)


def _snippet_to_table_cell(snippet: str | None) -> str:
    """Format a possibly multi-line code snippet as a single markdown table cell."""
    if not snippet:
        return "N/A"

    # A code span must be delimited by more backticks than it contains.
    longest_run = max((len(run) for run in re.findall("`+", snippet)), default=0)
    fence = "`" * (longest_run + 1)
    padding = " " if longest_run else ""
    return "<br>".join(
        f"{fence}{padding}{line}{padding}{fence}".replace("|", r"\|")
        for line in snippet.splitlines()
        if line.strip()
    )


def _is_attribute(param: DocstringParam) -> bool:
    """Check whether a parameter was documented in an Attributes section."""
    # docstring_parser 1.0 replaced the `args` list with a `key` string
    key = param.key if hasattr(param, "key") else param.args[0]
    return key == "attribute"


def docstring_metas_to_md_table(name: str, level: int, meta: list[TableItemT]) -> str:
    """Helper function to convert docstring meta to markdown table

    Parameters
    ----------
    name : str
        Name of the docstring meta (ex: Parameters, Returns, Raises)
    level : int
        Heading level for the markdown table
    meta : list[DocstringMetaT]
        List of docstring meta items to include in the table

    Returns
    -------
    str
        Markdown table representation of the docstring meta items
    """

    if len(meta) == 0:
        logger.warning(f"No items provided for {name} meta. Skipping table generation.")
        return ""

    meta_type = type(meta[0])
    if not all(isinstance(item, meta_type) for item in meta):
        raise ValueError("All items in meta list must be of the same type")

    logger.debug(f"Generating markdown table listing {len(meta)} {name}")
    singular_name = _SINGULAR_NAMES.get(name, name[:-1])

    # ruff: disable[E501]
    header = ""
    if meta_type == DocstringParam:
        header = f"{'#' * level} {name}\n{' | '.join([singular_name, 'Type', 'Optional', 'Default', 'Description'])}\n{' | '.join(['---'] * 5)}\n"
    elif meta_type == DocstringReturns:
        header = f"{'#' * level} {name}\n{' | '.join(['Type', 'Variable Name', 'Is Generator', 'Description'])}\n{' | '.join(['---'] * 4)}\n"
    elif meta_type == DocstringRaises:
        header = f"{'#' * level} {name}\n{' | '.join(['Error', 'Description'])}\n{' | '.join(['---'] * 2)}\n"
    elif meta_type == DocstringDeprecated:
        header = f"{'#' * level} {name}\n{' | '.join(['Version', 'Description'])}\n{' | '.join(['---'] * 2)}\n"
    elif meta_type == DocstringExample:
        header = f"{'#' * level} {name}\n{' | '.join(['Snippet', 'Description'])}\n{' | '.join(['---'] * 2)}\n"
    # Cannot use issubclass w/ DocstringElementProtocol since it's a protocol w/ non-method members
    elif isinstance(meta[0], DocToMarkdownElementProtocol):
        header = f"{'#' * level} {name}\n{' | '.join([singular_name, 'Description'])}\n{' | '.join(['---'] * 2)}\n"

    table = header
    for item in meta:
        description: str = ""
        if isinstance(item, DocstringMeta):
            description = item.description if item.description is not None else "N/A"
        elif isinstance(item, DocToMarkdownElementProtocol):
            description = (
                item.docstring.short_description
                if item.docstring.short_description is not None
                else "N/A"
            )

        description = _to_table_cell(description)

        if isinstance(item, DocstringParam):
            table += f"{_to_table_cell(item.arg_name)} | {_to_table_cell(item.type_name)} | {item.is_optional} | {_to_table_cell(item.default) if item.is_optional else 'N/A'} | {description}\n"
        elif isinstance(item, DocstringReturns):
            table += f"{_to_table_cell(item.type_name)} | {item.return_name if item.return_name is not None else 'N/A'} | {item.is_generator} | {description}\n"
        elif isinstance(item, DocstringRaises):
            table += f"{_to_table_cell(item.type_name)} | {description}\n"
        elif isinstance(item, DocstringDeprecated):
            table += f"{item.version} | {description}\n"
        elif isinstance(item, DocstringExample):
            table += f"{_snippet_to_table_cell(item.snippet)} | {description}\n"
        elif isinstance(item, DocToMarkdownElementProtocol):
            table += f"[{item.name}](#{item.anchor}) | {description}\n"

    # ruff: enable[E501]

    return table


class DocToMarkdownElement(DocToMarkdownElementProtocol):
    """Base class for elements that can be included in the markdown docs.

    Attributes
    ----------
    name : str
        Name of the element (ex: function name, class name)
    docstring : Docstring
        Parsed docstring object for the element
    signature : str
        Signature of the element (ex: function signature)
    level : int
        Heading level for the element in the markdown documentation.
        For example, 1 for module, 2 for class, 3 for method.
    anchor : str
        Target for links to the element. Defaults to the element name.

    """

    name: str
    docstring: Docstring
    signature: str | None = (
        None  # Signature is optional since modules may not have a signature
    )
    level: int
    anchor: str

    def __init__(
        self,
        name: str,
        docstring: Docstring,
        level: int,
        signature: str | None = None,
        anchor: str | None = None,
    ):
        """Initialize the element with its name, docstring, signature, and heading.

        Parameters
        ----------
        name : str
            Name of the element (ex: function name, class name)
        signature : str, optional
            Signature of the element (ex: function signature)
        docstring : Docstring
            Parsed docstring object for the element
        level : int
            Heading level for the element in the markdown documentation.
            For example, 1 for module, 2 for class, 3 for method.
        anchor : str, optional
            Target for links to the element, if it differs from the name.
        """
        self.name = name
        self.signature = signature
        self.docstring = docstring
        self.level = level
        self.anchor = anchor if anchor is not None else name

    def __repr__(self) -> str:
        """String representation of the element in markdown format.

        Returns
        -------
        str
            Markdown representation of the element.
        """

        repr = f'<a id="{self.anchor}"></a>\n\n' if self.anchor != self.name else ""
        repr += f"{'#' * self.level} {self.name}\n"
        repr += (
            f"```Python\n{self.signature}\n```\n" if self.signature is not None else ""
        )
        repr += (
            f"{self.docstring.description}\n"
            if self.docstring.description is not None
            else ""
        )

        sections: list[str] = []
        all_params = [m for m in self.docstring.meta if isinstance(m, DocstringParam)]
        attributes = [p for p in all_params if _is_attribute(p)]
        params = [p for p in all_params if not _is_attribute(p)]
        for header, items in (("Parameters", params), ("Attributes", attributes)):
            if items:
                sections.append(
                    docstring_metas_to_md_table(header, self.level + 1, items)
                )

        # Includes yielded values, which are distinguished by their own column
        returns = [m for m in self.docstring.meta if isinstance(m, DocstringReturns)]
        if returns:
            sections.append(
                docstring_metas_to_md_table("Returns", self.level + 1, returns)
            )

        if len(self.docstring.raises) > 0:
            sections.append(
                docstring_metas_to_md_table(
                    "Raises", self.level + 1, self.docstring.raises
                )
            )

        if len(self.docstring.examples) > 0:
            sections.append(
                docstring_metas_to_md_table(
                    "Examples", self.level + 1, self.docstring.examples
                )
            )

        for subc in ["classes", "functions", "methods"]:
            if hasattr(self, subc) and len(getattr(self, subc)) > 0:
                sections.append(
                    docstring_metas_to_md_table(
                        subc.capitalize(), self.level + 1, getattr(self, subc)
                    )
                )

        # Markdown continues a table or paragraph until a blank line, so a
        # heading right after one would render as a table row or plain text.
        for section in sections:
            if section and not repr.endswith("\n\n"):
                repr += "\n"
            repr += section

        for subc in ["classes", "functions", "methods"]:
            if hasattr(self, subc):
                for element in getattr(self, subc):
                    repr += f"\n{element.__repr__()}"

        return repr


class FunctionElement(DocToMarkdownElement):
    """Class for representing function docstrings."""

    ...


def _get_method_signature(name: str, member: object) -> str | None:
    """Get the signature of a class member, or None if it is not a method/property."""
    decorator = ""
    func = member
    if isinstance(member, (staticmethod, classmethod)):
        decorator = f"@{type(member).__name__}\n"
        func = member.__func__
    elif isinstance(member, property):
        decorator = "@property\n"
        func = member.fget
    elif isinstance(member, cached_property):
        decorator = "@cached_property\n"
        func = member.func

    if not inspect.isfunction(func):
        return None
    return f"{decorator}def {name}{sanitize_signature(str(inspect.signature(func)))}"


class ClassElement(DocToMarkdownElement):
    """Representation of class docstrings, which can contain methods as sub-elements.

    Attributes
    ----------
    methods : list[FunctionElement]
        List of methods defined in the class, represented as FunctionElement objects.
    """

    methods: list[FunctionElement]

    def __init__(
        self,
        cls: type,
        include_private: bool = False,
        private_whitelist: list[str] | None = None,
    ):
        """Initialize a class's docstring representation.

        Includes the class's name, signature, docstring, and heading.

        Parameters
        ----------
        cls : type
            The class to parse for docstrings and sub-elements
        include_private : bool, default=False
            Whether to include private members in the documentation.
        private_whitelist : list[str], optional
            List of private member names to include even if include_private is False.
        """

        bases = ", ".join(base_cls.__name__ for base_cls in cls.__bases__)
        signature = (
            f"class {cls.__name__}({bases})"
            if len(cls.__bases__) > 0
            else f"class {cls.__name__}"
        )
        super().__init__(
            name=cls.__name__,
            signature=signature,
            docstring=parse(
                cls.__doc__
                if cls.__doc__ is not None
                else f"Description for {cls.__name__}",
                style=Style.NUMPYDOC,
            ),
            level=2,
        )

        target_methods = {
            method_name: signature
            for method_name, method in cls.__dict__.items()
            if (signature := _get_method_signature(method_name, method)) is not None
            and (
                include_private
                or not method_name.startswith("_")
                or (private_whitelist and method_name in private_whitelist)
            )
        }
        self.methods = [
            FunctionElement(
                name=method_name,
                signature=signature,
                docstring=parse(
                    getattr(cls, method_name).__doc__
                    if getattr(cls, method_name).__doc__ is not None
                    else f"Description for {method_name}()",
                    style=Style.NUMPYDOC,
                ),
                level=3,
                anchor=f"{cls.__name__}.{method_name}",
            )
            for method_name, signature in target_methods.items()
        ]


class ModuleElement(DocToMarkdownElement):
    """Representation of module docstrings, contain classes and funcs as sub-elements.

    Attributes
    ----------
    classes : list[ClassElement]
        List of classes defined in the module, represented as ClassElement objects
    functions : list[FunctionDocstring]
        List of funcs defined in the module, represented as FunctionDocstring objects
    """

    classes: list[ClassElement]
    functions: list[FunctionElement]

    def __init__(
        self,
        module: ModuleType,
        include_private: bool = False,
        private_whitelist: list[str] | None = None,
    ):
        """Initialize the ModuleElement with the module's name, docstring, and heading.

        Also parses the classes and functions defined in the module as sub-elements.

        Parameters
        ----------
        module : ModuleType
            The module to parse for docstrings and sub-elements
        include_private : bool, default=False
            Whether to include private members in the documentation.
        private_whitelist : list[str], optional
            List of private member names to include even if include_private is False.
        """

        super().__init__(
            name=module.__name__,
            signature=None,
            docstring=parse(
                module.__doc__
                if module.__doc__ is not None
                else f"Description for {module.__name__} module",
                style=Style.NUMPYDOC,
            ),
            level=1,
        )

        all_classes, all_functions = get_cls_and_func_defined_in_module(module)

        self.classes = [
            ClassElement(
                cls=cls,
                include_private=include_private,
                private_whitelist=private_whitelist,
            )
            for cls_name, cls in all_classes.items()
            if not cls_name.startswith("_")
            or include_private
            or (private_whitelist and cls_name in private_whitelist)
        ]

        self.functions = [
            FunctionElement(
                name=func_name,
                signature=f"def {func_name}{sanitize_signature(str(inspect.signature(func)))}",  # noqa: E501
                docstring=parse(
                    getattr(module, func_name).__doc__
                    if getattr(module, func_name).__doc__ is not None
                    else f"Description for {func_name}()",
                    style=Style.NUMPYDOC,
                ),
                level=2,
            )
            for func_name, func in all_functions.items()
            if not func_name.startswith("_")
            or include_private
            or (private_whitelist and func_name in private_whitelist)
        ]


def get_target_python_files(
    input_path: Path, include_private: bool, private_whitelist: list[str] | None
) -> list[Path]:
    """Helper function to get list of target python files to process

    Parameters
    ----------
    input_path : Path
        Path to the input file or directory containing files to parse
    include_private : bool
        Whether to include private members (those starting with an underscore)

    Returns
    -------
    List[Path]
        List of paths to target python files to process
    """

    all_src_files: list[Path] = []

    # Find all python files at the input path
    if input_path.is_file():
        all_src_files.append(input_path)
    else:
        for file_path in input_path.glob("**/*.py"):
            if file_path.is_file():
                all_src_files.append(file_path)

    if not include_private:
        src_files = []
        for file in all_src_files:
            if (
                file.name.startswith("_")
                and file.name != "__init__.py"
                and (private_whitelist is None or file.name not in private_whitelist)
            ):
                logger.info(f"Ignoring private file {file.name}")
            else:
                src_files.append(file)
        return src_files
    else:
        return all_src_files


def _import_source_file(src_file: Path, input_path: Path) -> ModuleType:
    """Import a source file, even if the package it belongs to is not installed."""
    import_root = get_import_root(src_file, input_path)
    parts = list(src_file.relative_to(import_root).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    module_name = ".".join(parts)
    logger.info(f"Processing file {src_file} as module {module_name}")

    # Appended rather than prepended, so that installed packages (which may include
    # generated or compiled modules missing from the source tree) take precedence.
    original_sys_path = sys.path.copy()
    sys.path.append(str(import_root))
    try:
        importlib.invalidate_caches()
        logger.debug(f"Importing module {module_name} from file {src_file}...")
        module = importlib.import_module(module_name)
    finally:
        sys.path[:] = original_sys_path
    logger.debug(f"Successfully imported module {module_name}")

    module_file = getattr(module, "__file__", None)
    if module_file is None or not src_file.samefile(module_file):
        logger.warning(
            f"Module {module_name} was imported from {module_file}, not {src_file}"
        )
    return module


def npdoc2md(
    input_path: Path,
    output_path: Path,
    include_private: bool = False,
    private_whitelist: list[str] | None = None,
) -> dict[Path, str]:
    """Main function for converting docstrings to markdown

    This function orchestrates the process of converting docstrings in Python files
    to markdown format. It identifies the target Python files, imports them to
    access their docstrings, and then parses the docstrings to generate markdown docs.

    Parameters
    ----------
    input_path : Path
        Path to the input file or directory containing files to parse
    output_path : Path
        Path to the output directory where markdown files will be saved
    include_private : bool, optional
        Whether to ignore private members, by default False
    private_whitelist : list[str], default=[]
        List of private member names to include even if include_private is False

    Returns
    -------
    dict[Path, str]
        A dictionary mapping output file paths to their generated markdown content
    """

    # Relative paths such as "." do not include the name of the package directory
    input_path = Path(os.path.abspath(input_path))

    logger.info(f"Searching for Python files in {input_path}...")
    src_files = get_target_python_files(input_path, include_private, private_whitelist)
    output_files: dict[Path, str] = {}

    for src_file in src_files:
        module = _import_source_file(src_file, input_path)

        output_file_path = get_target_output_file_path(
            src_file, input_path, output_path
        )
        md_text = ModuleElement(
            module, include_private=include_private, private_whitelist=private_whitelist
        ).__repr__()
        output_files[output_file_path] = md_text

    return output_files
