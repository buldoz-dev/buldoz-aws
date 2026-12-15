"""Test session setup: the registry bundle is built, not checked in
(docs/plan/m2-cloudcontrol-generic.md § Scale). Build it once, before any
test, when it is missing or is not the build the report records."""


def pytest_configure(config):
    from buldoz_aws.registry.build import ensure

    ensure()
