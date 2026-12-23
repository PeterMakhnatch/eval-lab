import random
from collections.abc import Awaitable, Callable

Docker = Callable[..., Awaitable[str]]
Commit = Callable[[str], Awaitable[None]]


class KeepOne:
    def __init__(self, run: str, seed: str, trial: str, docker: Docker, commit: Commit) -> None:
        if not seed.strip():
            raise ValueError("record_one needs a seed text")
        assert run and trial
        self.run = run
        self.rng = random.Random(f"{seed}/{trial}")
        self.docker = docker
        self.commit = commit
        self.seen = 0
        self.kept: int | None = None
        self.fresh: int | None = None
        self.unsure = ""
        self.final = ""
        self.problems: list[str] = []

    def tag(self, name: str) -> str:
        return f"midgame/{self.run}:{name}"

    async def save(self, image: str) -> None:
        assert not self.unsure
        self.unsure = image
        await self.commit(image)
        self.unsure = ""

    async def remove(self, image: str) -> None:
        assert image.startswith(f"midgame/{self.run}:")
        try:
            if await self.docker("image", "ls", "--quiet", image):
                await self.docker("image", "rm", image)
        except (OSError, RuntimeError) as error:
            raise RuntimeError(f"{image} is not removed: {error}") from error

    async def confirm(self) -> None:
        if self.fresh is None:
            return
        if self.kept is not None:
            await self.remove(self.tag(f"step-{self.kept}"))
        self.kept, self.fresh = self.fresh, None

    async def after_step(self, step: int) -> str:
        assert step == self.seen + 1, "each step is seen once"
        try:
            await self.confirm()
            self.seen = step
            if self.rng.random() < 1 / step:
                await self.save(self.tag(f"step-{step}"))
                self.fresh = step
        except (OSError, RuntimeError) as error:
            self.problems.append(str(error)[:300])
            raise
        assert self.kept is not None or self.fresh is not None
        return ""

    async def drop_unsure(self) -> None:
        if self.unsure:
            await self.remove(self.unsure)
            self.unsure = ""

    async def drop_last(self) -> None:
        if self.fresh is not None:
            await self.remove(self.tag(f"step-{self.fresh}"))
            self.fresh = None

    async def save_final(self) -> None:
        if not self.problems:
            await self.save(self.tag("final"))
            self.final = self.tag("final")

    async def finish(self, replies: int, final: bool) -> None:
        assert self.seen <= replies <= self.seen + 1, "at most 1 reply has no finished step"
        settle = self.confirm if replies > self.seen else self.drop_last
        work: list[Callable[[], Awaitable[None]]] = [self.drop_unsure, settle]
        work += [self.save_final, self.drop_unsure] if final else []
        for part in work:
            try:
                await part()
            except (OSError, RuntimeError) as error:
                self.problems.append(str(error)[:300])

    def as_dict(self) -> dict:
        problems = list(self.problems)
        if self.unsure or self.fresh is not None:
            problems.append("the run ended before its images were in order")
        image = "" if self.kept is None else self.tag(f"step-{self.kept}")
        return {
            "kept_step": self.kept,
            "kept_image": image,
            "final_image": self.final,
            "image_problems": problems,
        }
