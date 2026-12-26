"""Bundle a small, pinned Lake project and the core benchmark in wheels."""
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py


class BundledBuild(build_py):
    def run(self):
        super().run()
        for line in Path("MANIFEST.in").read_text().splitlines():
            for filename in line.removeprefix("include ").split():
                destination = Path(self.build_lib, "agent", "_bundled", filename)
                destination.parent.mkdir(parents=True, exist_ok=True)
                self.copy_file(filename, str(destination))


setup(cmdclass={"build_py": BundledBuild})
