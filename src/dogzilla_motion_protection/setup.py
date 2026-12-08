from setuptools import setup

package = "dogzilla_motion_protection"

setup(
    name=package,
    version="0.1.0",
    packages=[package],
    data_files=[
        ("share/ament_index/resource_index/packages", ["resource/" + package]),
        ("share/" + package, ["package.xml"]),
    ],
    install_requires=["setuptools"],
    zip_safe=True,
    maintainer="DOGZILLA integration team",
    maintainer_email="maintainers@example.invalid",
    description="Session-bound motion protection for DOGZILLA",
    license="Proprietary",
    tests_require=["pytest"],
    entry_points={
        "console_scripts": ["motion_protection = dogzilla_motion_protection.node:main"]
    },
)
