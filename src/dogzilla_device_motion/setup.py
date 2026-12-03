from glob import glob

from setuptools import setup

package = "dogzilla_device_motion"
setup(
    name=package,
    version="0.1.0",
    packages=[package],
    data_files=[
        ("share/ament_index/resource_index/packages", ["resource/" + package]),
        ("share/" + package, ["package.xml"]),
        ("share/" + package + "/launch", glob("launch/*.launch.py")),
    ],
    install_requires=["setuptools"],
    tests_require=["pytest"],
    maintainer="DOGZILLA integration team",
    maintainer_email="maintainers@example.invalid",
    description="Protected motion execution and per-axis write receipts.",
    license="Proprietary",
    entry_points={
        "console_scripts": ["motion_device = dogzilla_device_motion.node:main"]
    },
)
