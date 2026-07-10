#!/usr/bin/env python3
"""
Command-line interface for converting RDF/OWL ontology files to Kadi4Mat
collections and records.

Supported formats (detected from the input file extension):
    Turtle       .ttl, .turtle
    RDF/XML      .owl, .rdf, .xml
    N-Triples    .nt
    Notation3    .n3
    JSON-LD      .jsonld
    TriG         .trig
    N-Quads      .nq, .nquads

Usage:
    python ontology2kadi.py --file ontology.ttl --instance demo_instance
    python ontology2kadi.py --file ontology.owl --instance my_instance
    python ontology2kadi.py --file ontology.jsonld

The conversion logic is implemented in converter.py. This module provides
a terminal-oriented interface and progress reporting.
"""

import argparse
import sys
from pathlib import Path
from typing import Any

from converter import convert_ttl_to_kadi


SUPPORTED_EXTENSIONS = {
    ".ttl",
    ".turtle",
    ".owl",
    ".rdf",
    ".xml",
    ".nt",
    ".n3",
    ".jsonld",
    ".trig",
    ".nq",
    ".nquads",
}


def print_progress(percent: int, message: str) -> None:
    """Display a simple single-line terminal progress bar."""
    percent = max(0, min(100, int(percent)))
    bar_length = 40
    filled = int(bar_length * percent / 100)
    bar = "#" * filled + "-" * (bar_length - filled)

    sys.stdout.write(f"\r[{bar}] {percent:3d}%  {message[:60]:60}")
    sys.stdout.flush()

    if percent >= 100:
        sys.stdout.write("\n")


def parse_arguments() -> argparse.Namespace:
    """Parse and validate command-line arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Convert an RDF/OWL ontology file into Kadi4Mat records and "
            "collections. The RDF serialization is detected from the file "
            "extension."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python ontology2kadi.py --file ontology.ttl\n"
            "  python ontology2kadi.py --file ontology.owl --instance my_instance\n"
            "  python ontology2kadi.py --file ontology.jsonld --instance demo_instance"
        ),
    )

    parser.add_argument(
        "--file",
        required=True,
        type=Path,
        metavar="PATH",
        help="Path to an RDF/OWL ontology file.",
    )
    parser.add_argument(
        "--instance",
        default="demo_instance",
        metavar="NAME",
        help="Target Kadi4Mat instance name (default: demo_instance).",
    )

    args = parser.parse_args()

    if not args.file.is_file():
        parser.error(f"Input file does not exist or is not a regular file: {args.file}")

    suffix = args.file.suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        supported = ", ".join(sorted(SUPPORTED_EXTENSIONS))
        parser.error(
            f"Unsupported input extension '{suffix or '[none]'}'. "
            f"Supported extensions: {supported}"
        )

    return args


def print_result(result: dict[str, Any]) -> None:
    """Print a concise conversion result."""
    print("\nConversion completed successfully.")
    print(f"  Ontology title  : {result.get('ontology_title', 'Not available')}")
    print(f"  Collection ID   : {result.get('collection_id', 'Not available')}")
    print(f"  Records created : {result.get('record_count', 'Not available')}")
    print(f"  Status          : {result.get('status', 'Not available')}")


def main() -> int:
    """Run the CLI and return a shell-compatible process exit status."""
    args = parse_arguments()
    file_path = args.file.resolve()

    print(
        f"\nStarting ontology conversion\n"
        f"  File     : {file_path}\n"
        f"  Instance : {args.instance}\n"
    )

    try:
        result = convert_ttl_to_kadi(
            file_path=str(file_path),
            kadi_instance=args.instance,
            progress_callback=print_progress,
        )
    except KeyboardInterrupt:
        print("\nConversion cancelled by user.", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"\nConversion failed: {exc}", file=sys.stderr)
        return 1
    except Exception:
        print(
            "\nConversion failed due to an unexpected error. "
            "Enable application logging to obtain diagnostic details.",
            file=sys.stderr,
        )
        return 1

    if not isinstance(result, dict):
        print(
            "\nConversion failed: converter returned an unexpected result type.",
            file=sys.stderr,
        )
        return 1

    status = str(result.get("status", "")).lower()
    if status in {"failed", "error", "failure"}:
        print("\nConversion reported a failure.", file=sys.stderr)

        message = result.get("message") or result.get("error")
        if message:
            print(f"  Details: {message}", file=sys.stderr)

        return 1

    print_result(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())