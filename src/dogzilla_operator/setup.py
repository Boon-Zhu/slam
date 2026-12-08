from setuptools import setup

PACKAGE = "dogzilla_operator"

setup(
    name=PACKAGE,
    version="0.1.0",
    packages=[PACKAGE],
    package_data={PACKAGE: ["operator.html", "operator.js"]},
    data_files=[
        ("share/ament_index/resource_index/packages", ["resource/" + PACKAGE]),
        ("share/" + PACKAGE, ["package.xml"]),
    ],
    install_requires=["setuptools"],
    zip_safe=False,
    maintainer="DOGZILLA integration team",
    maintainer_email="maintainers@example.invalid",
    description="Browser and CLI sessions for attended motion.",
    license="Proprietary",
    tests_require=["pytest"],
    entry_points={
        "console_scripts": [
            "operator_session = dogzilla_operator.node:main",
            "operatorctl = dogzilla_operator.operator_cli:main",
            "operator_receive = dogzilla_operator.transfer:main",
        ]
    },
)
