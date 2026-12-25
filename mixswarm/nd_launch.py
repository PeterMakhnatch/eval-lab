import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
VERIFIER_NETWORK = HERE / "nd_net_verifier.yaml"
FACTORY = "create_environment_from_config"
VERIFIER_MARK = "__verifier__"


def share_tools(package: Any) -> None:
    places = package.__path__
    assert len(places) >= 1
    if str(HERE) not in places:
        places.append(str(HERE))


def with_verifier_network(stock: Callable[..., Any]) -> Callable[..., Any]:
    def create(cls: type, *args: Any, **kwargs: Any) -> Any:
        assert not args and "config" in kwargs and "session_id" in kwargs, (
            "Harbor calls the environment factory in another form"
        )
        if VERIFIER_MARK in kwargs["session_id"]:
            config = kwargs["config"]
            assert not config.extra_docker_compose, "the verifier has compose files already"
            network = {"extra_docker_compose": [VERIFIER_NETWORK]}
            kwargs["config"] = config.model_copy(update=network)
            print(f"verifier {kwargs['session_id']} gets {VERIFIER_NETWORK.name}", flush=True)
        return stock(cls, **kwargs)

    return create


def main() -> int:
    import mixswarm

    share_tools(mixswarm)
    from harbor.cli.main import app
    from harbor.environments.factory import EnvironmentFactory

    assert VERIFIER_NETWORK.is_file()
    stock = getattr(EnvironmentFactory, FACTORY).__func__
    changed = classmethod(with_verifier_network(stock))
    setattr(EnvironmentFactory, FACTORY, changed)
    return app() or 0


if __name__ == "__main__":
    sys.exit(main())
