"""Staging tests.

The ordering assertion is the important one: when staging finishes, the local
``:latest`` must point exactly where it pointed before. Everything else about
this design rests on that, because it is what stops a half-finished or refused
ticket from turning an unrelated crash-restart into a deploy.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from deployer.podman import REVISION_LABEL, ImageRef, PodmanError
from deployer.registry import Probe, Service
from deployer.signature import SignatureError
from deployer.stage import (
    Proof,
    StageError,
    Staged,
    Verdict,
    classify_revision,
    stage,
    tag_suffix,
    unit_shape_ok,
)

OLD = "sha256:0000old"
NEW = "sha256:1111new"
OLD_REV = "f0effffab7fc0b0f8476c14f5794e0da60256eb0"
NEW_REV = "635cdda3c8632d1b5aed4cc22943895205ce5138"
IMAGE = "quay.io/crunchtools/acquacotta"
UNIT = "acquacotta.crunchtools.com.service"
BUILD_DEADLINE = 1800


def service(**over: Any) -> Service:
    base: dict[str, Any] = {
        "name": "acquacotta.crunchtools.com",
        "repo": "crunchtools/acquacotta",
        "image": IMAGE,
        "unit": UNIT,
        "probe": Probe(kind="http", url="http://127.0.0.1:8080/"),
        "nagios_host": "ctr-acquacotta.crunchtools.com",
        "requestors": ("developer1",),
        "build_deadline": BUILD_DEADLINE,
    }
    return Service(**{**base, **over})


class FakeSystemd:
    """Returns ExecStart/ExecStartPre in systemd's own structure shape."""

    def __init__(self, exec_start: str | None, exec_start_pre: list[str] | None = None) -> None:
        self._start = [("/usr/bin/podman", exec_start.split(), False)] if exec_start else []
        self._pre = [("/usr/bin/podman", line.split(), False) for line in (exec_start_pre or [])]

    async def property(self, unit: str, name: str, interface: str = "") -> Any:
        del unit, interface
        return self._start if name == "ExecStart" else self._pre


DIGEST_OLD = "sha256:" + "0" * 64
DIGEST_NEW = "sha256:" + "1" * 64
DIGEST_OTHER = "sha256:" + "2" * 64
PR_HEAD = "9999888877776666555544443333222211110000"
GATED_TAG = f"gated-{NEW_REV}"


class FakeSignatures:
    """The registry's tags and the fleet's signatures, as the stager sees them."""

    def __init__(
        self,
        tags: dict[str, str] | None = None,
        signed: set[str] | None = None,
        reasons: dict[str, str] | None = None,
    ) -> None:
        #: tag -> digest. A tag missing here is absent from the registry.
        self.tags = {"latest": DIGEST_NEW} if tags is None else tags
        #: Digests that verify. Anything else raises SignatureError.
        self.signed = {DIGEST_NEW} if signed is None else signed
        #: digest -> the reason verify gives, when it is not the plain "unsigned".
        self.reasons = reasons or {}
        self.resolves: list[str] = []
        self.verified: list[tuple[str, str, str]] = []
        #: Called after every resolve with the tag just resolved, to move the
        #: registry under the stager's feet.
        self.after_resolve: Callable[[str], None] | None = None

    async def resolve(self, image: str, tag: str) -> str | None:
        del image
        self.resolves.append(tag)
        digest = self.tags.get(tag)
        if self.after_resolve is not None:
            self.after_resolve(tag)
        return digest

    async def verify(self, image: str, digest: str, repo: str) -> None:
        self.verified.append((image, digest, repo))
        if digest not in self.signed:
            raise SignatureError(self.reasons.get(digest, f"{image}@{digest} has no signature"))


def promoted_gated(**over: Any) -> FakeSignatures:
    """``gated-<commit>`` and ``:main`` both name the (signed) candidate digest."""
    return FakeSignatures({GATED_TAG: DIGEST_NEW, "main": DIGEST_NEW, **over})


class FakePodman:
    """Records every pull and tag, which is how the ordering is asserted."""

    def __init__(
        self,
        running_image: str = OLD,
        images: dict[str, str] | None = None,
        labels: dict[str, str] | None = None,
    ):
        self.tags: list[tuple[str, str]] = []
        self.untags: list[tuple[str, str]] = []
        self.pulls: list[str] = []
        #: digest -> the image id pulling it yields. A digest missing here
        #: fails to pull, as an absent manifest does.
        self._images = {DIGEST_NEW: NEW} if images is None else images
        #: What podman says the container was created from. The gate reads this
        #: rather than guessing which word of `podman run` is the image.
        self.reference = f"{IMAGE}:latest"
        self._running = running_image
        # `labels or {...}` would treat an explicitly empty dict as "not given",
        # which is the case the no-revision test is trying to set up.
        self._labels = {OLD: OLD_REV, NEW: NEW_REV} if labels is None else labels

    async def inspect_container(self, name: str) -> dict[str, Any]:
        del name
        if not self._running:
            return {"ImageName": self.reference}
        return {"Image": self._running, "ImageName": self.reference}

    async def inspect_image(self, name: str) -> ImageRef:
        rev = self._labels.get(name)
        return ImageRef(id=name, digest=None, tags=(), labels={REVISION_LABEL: rev} if rev else {})

    async def pull(self, reference: str) -> str:
        self.pulls.append(reference)
        _, _, digest = reference.partition("@")
        if digest not in self._images:
            raise PodmanError(f"{reference}: manifest unknown")
        return self._images[digest]

    async def tag(self, name: str, reference: str) -> None:
        self.tags.append((name, reference))

    async def untag(self, name: str, reference: str) -> None:
        self.untags.append((name, reference))

    def candidate_tags(self) -> list[tuple[str, str]]:
        return [(name, ref) for name, ref in self.tags if ":candidate-" in ref]


UNIT_LATEST = f"run -d {IMAGE}:latest"


async def run_stage(
    podman: FakePodman, signatures: FakeSignatures | None = None, wanted: str = NEW_REV
) -> Staged:
    return await stage(podman, FakeSystemd(UNIT_LATEST), signatures or FakeSignatures(), service(), wanted)


def container(reference: str = f"{IMAGE}:latest") -> dict[str, Any]:
    """What podman reports for a running container, as the gate reads it."""
    return {"Image": OLD, "ImageName": reference}


async def test_a_well_shaped_unit_passes_the_gate() -> None:
    await unit_shape_ok(FakeSystemd(f"run -d --name x {IMAGE}:latest"), service(), container())


async def test_the_image_need_not_be_the_last_argument() -> None:
    # `podman run ... IMAGE CMD ARGS` is the ordinary shape for anything that
    # takes arguments of its own. mcp-pcloud's real unit ends `--port 8028`,
    # and an ends-with check refused it -- found on the real units, not here.
    await unit_shape_ok(
        FakeSystemd(f"run -d --name x {IMAGE}:latest --transport streamable-http --port 8028"),
        service(),
        container(),
    )


async def test_a_container_running_a_pinned_tag_is_refused() -> None:
    # The question the gate exists to answer: would moving :latest change what
    # this runs. podman answers it directly.
    with pytest.raises(StageError, match="is running"):
        await unit_shape_ok(FakeSystemd(f"run -d {IMAGE}:6.8.0"), service(), container(f"{IMAGE}:6.8.0"))


async def test_a_unit_that_merely_mentions_latest_is_refused() -> None:
    # The hole in looking for the reference anywhere in the command line: a
    # unit that runs something else and passes ours as an option value.
    with pytest.raises(StageError, match="is running"):
        await unit_shape_ok(
            FakeSystemd(f"run -d -e MIRROR={IMAGE}:latest localhost/other:1.0"),
            service(),
            container("localhost/other:1.0"),
        )


async def test_a_unit_changed_since_the_container_started_is_refused() -> None:
    # The container answers for the present. A unit edited since does not, and
    # the next restart would start something else.
    with pytest.raises(StageError, match="does not name it"):
        await unit_shape_ok(FakeSystemd(f"run -d {IMAGE}:6.8.0"), service(), container())


async def test_a_unit_naming_the_same_image_twice_is_refused() -> None:
    with pytest.raises(StageError, match="names both"):
        await unit_shape_ok(
            FakeSystemd(f"run -d --name x {IMAGE}:latest --fallback {IMAGE}:6.8.0"),
            service(),
            container(),
        )


async def test_a_container_with_no_image_name_is_refused() -> None:
    with pytest.raises(StageError, match="an unnamed image"):
        await unit_shape_ok(FakeSystemd(f"run -d {IMAGE}:latest"), service(), {"Image": OLD})


async def test_a_unit_that_pulls_on_start_is_refused() -> None:
    systemd = FakeSystemd(f"run -d {IMAGE}:latest", [f"podman pull {IMAGE}:latest"])
    with pytest.raises(StageError, match="pulls on start"):
        await unit_shape_ok(systemd, service(), container())


async def test_an_unreadable_exec_start_is_refused_not_assumed_fine() -> None:
    with pytest.raises(StageError, match="cannot read ExecStart"):
        await unit_shape_ok(FakeSystemd(None), service(), container())


async def test_staging_never_touches_the_local_latest() -> None:
    podman = FakePodman()
    staged = await run_stage(podman)

    assert podman.tags[0] == (OLD, f"localhost/acquacotta:rollback-{OLD_REV[:12]}")
    assert podman.tags[1] == (NEW, f"localhost/acquacotta:candidate-{NEW_REV[:12]}")
    assert [ref for _, ref in podman.tags if ":latest" in ref] == []
    assert all(ref != f"{IMAGE}:latest" for _, ref in podman.tags)
    assert not podman.untags
    assert staged.candidate_revision == NEW_REV
    assert staged.outgoing_revision == OLD_REV


async def test_a_candidate_that_is_the_running_image_is_staged_unchanged() -> None:
    podman = FakePodman(running_image=OLD, images={DIGEST_NEW: OLD})
    staged = await run_stage(podman, wanted=OLD_REV)
    assert staged.candidate_image_id == OLD
    assert all(ref != f"{IMAGE}:latest" for _, ref in podman.tags)


async def test_a_candidate_tagging_failure_propagates_and_leaves_latest_alone() -> None:
    class FailsToTag(FakePodman):
        async def tag(self, name: str, reference: str) -> None:
            if "candidate-" in reference:
                raise PodmanError("no space left on device")
            await super().tag(name, reference)

    podman = FailsToTag()
    with pytest.raises(PodmanError, match="no space left"):
        await run_stage(podman)
    assert all(ref != f"{IMAGE}:latest" for _, ref in podman.tags)


async def test_a_container_with_no_image_id_is_refused() -> None:
    with pytest.raises(StageError, match="no image id"):
        await run_stage(FakePodman(running_image=""))


async def test_an_uninspectable_container_is_refused_with_the_reason() -> None:
    class Broken(FakePodman):
        async def inspect_container(self, name: str) -> dict[str, Any]:
            del name
            raise PodmanError("no such container")

    with pytest.raises(StageError, match="no such container"):
        await run_stage(Broken())


async def test_an_image_with_no_revision_label_still_gets_a_rollback_tag() -> None:
    # Falls back to the image id: a rollback tag that cannot be formed would
    # mean deploying with no way back.
    staged = await run_stage(FakePodman(labels={}))
    # The id's "sha256:" prefix is dropped: a tag cannot contain a colon, and a
    # rollback tag that failed to exist would leave no route back.
    assert staged.rollback_tag == "localhost/acquacotta:rollback-0000old"
    assert ":" not in staged.rollback_tag.rpartition(":")[2]
    assert staged.outgoing_revision is None


@pytest.mark.parametrize(
    ("revision", "age", "expected"),
    [
        (NEW_REV, 10, Verdict.MATCH),
        (NEW_REV.upper(), 10, Verdict.MATCH),
        (OLD_REV, 10, Verdict.WAITING),
        (None, 10, Verdict.WAITING),
        (OLD_REV, BUILD_DEADLINE - 1, Verdict.WAITING),
        (OLD_REV, BUILD_DEADLINE, Verdict.STALE),
        (None, BUILD_DEADLINE + 1, Verdict.STALE),
    ],
)
def test_a_mismatch_is_waiting_until_the_build_deadline(
    revision: str | None, age: int, expected: Verdict
) -> None:
    # A seat files the ticket when it merges; CI builds afterwards. For the
    # first build_deadline a mismatch means "not yet", after it means "not
    # coming".
    assert classify_revision(revision, NEW_REV, age, service(), proof=Proof.PROMOTED) is expected


@pytest.mark.parametrize(("age", "expected"), [(10, Verdict.WAITING), (BUILD_DEADLINE, Verdict.UNPROMOTED)])
def test_a_matching_label_without_promotion_is_never_a_match(age: int, expected: Verdict) -> None:
    # The label says which code, not that main or a release carried it.
    assert classify_revision(NEW_REV, NEW_REV, age, service()) is expected


@pytest.mark.parametrize(
    ("revision", "image_id", "expected"),
    [
        (NEW_REV, OLD, NEW_REV[:12]),
        (None, "sha256:abcdef0123456789", "abcdef012345"),
        (None, "abcdef0123456789", "abcdef012345"),
        ("", "sha256:abc", "abc"),
    ],
)
def test_a_tag_suffix_never_contains_a_colon(revision: str | None, image_id: str, expected: str) -> None:
    suffix = tag_suffix(revision, image_id)
    assert suffix == expected
    assert ":" not in suffix


# Build once per PR (constitution container-release, RT#1550): gated-<merge
# sha> equal to :main or :latest says main or a release promoted that commit,
# and promote signs it, so a promoted candidate must verify.
PR_HEAD_GATED = f"gated-{PR_HEAD}"
HEAD_LABELS = {OLD: OLD_REV, NEW: PR_HEAD}
PULL_NEW = f"{IMAGE}@{DIGEST_NEW}"
REPO = "crunchtools/acquacotta"


def no_candidate_tag(podman: FakePodman) -> None:
    assert podman.candidate_tags() == []
    assert all(ref != f"{IMAGE}:latest" for _, ref in podman.tags)
    assert not podman.untags


async def test_a_signed_gated_digest_main_promoted_is_a_match() -> None:
    podman = FakePodman()
    sigs = promoted_gated()
    staged = await run_stage(podman, sigs)
    assert staged.candidate_gated and staged.candidate_image_id == NEW
    assert (
        classify_revision(staged.candidate_revision, NEW_REV, 10, service(), proof=staged.proof)
        is Verdict.MATCH
    )
    assert sigs.verified == [(IMAGE, DIGEST_NEW, REPO)]
    assert podman.pulls == [PULL_NEW]
    assert staged.candidate_digest == DIGEST_NEW
    assert "latest" not in sigs.resolves
    assert [ref for _, ref in podman.tags if ":latest" in ref] == []
    assert not podman.untags


async def test_a_released_gated_digest_is_a_match_after_main_moved_on() -> None:
    """release-follow's path: the ticket names the :latest revision, main is ahead."""
    podman = FakePodman()
    sigs = FakeSignatures({GATED_TAG: DIGEST_NEW, "main": DIGEST_OTHER, "latest": DIGEST_NEW})
    staged = await run_stage(podman, sigs)
    assert staged.candidate_gated and staged.candidate_promoted
    assert sigs.resolves == [GATED_TAG, "main", "latest"]
    assert podman.pulls == [PULL_NEW]


@pytest.mark.parametrize(("age", "expected"), [(10, Verdict.WAITING), (BUILD_DEADLINE, Verdict.UNPROMOTED)])
async def test_an_unpromoted_gated_image_is_not_verified_and_stages(age: int, expected: Verdict) -> None:
    """A gated tag alone also exists for a PR head that never merged."""
    podman = FakePodman(labels={OLD: OLD_REV, NEW: PR_HEAD})
    sigs = FakeSignatures(
        {PR_HEAD_GATED: DIGEST_NEW, "main": DIGEST_OTHER, "latest": DIGEST_OLD}, signed=set()
    )
    staged = await run_stage(podman, sigs, wanted=PR_HEAD)
    assert sigs.verified == []  # never signed, never promoted: not a refusal, a verdict
    assert not staged.candidate_gated and not staged.candidate_promoted
    assert staged.candidate_revision == PR_HEAD  # the label matches the ticket ...
    verdict = classify_revision(staged.candidate_revision, PR_HEAD, age, service(), proof=staged.proof)
    assert verdict is expected  # ... but nothing promoted it
    assert podman.pulls == [f"{IMAGE}@{DIGEST_NEW}"]
    assert all(ref != f"{IMAGE}:latest" for _, ref in podman.tags)


@pytest.mark.parametrize(("age", "expected"), [(10, Verdict.WAITING), (BUILD_DEADLINE, Verdict.STALE)])
async def test_an_unpromoted_gated_image_with_another_label_waits_then_goes_stale(
    age: int, expected: Verdict
) -> None:
    sigs = FakeSignatures({GATED_TAG: DIGEST_NEW, "main": DIGEST_OTHER}, signed=set())
    staged = await run_stage(FakePodman(labels={OLD: OLD_REV, NEW: PR_HEAD}), sigs)
    assert sigs.verified == []
    verdict = classify_revision(staged.candidate_revision, NEW_REV, age, service(), proof=staged.proof)
    assert verdict is expected


async def test_an_absent_latest_is_not_a_promotion() -> None:
    sigs = FakeSignatures({GATED_TAG: DIGEST_NEW, "main": DIGEST_OTHER}, signed=set())
    staged = await run_stage(FakePodman(), sigs)
    assert not staged.candidate_gated
    assert sigs.verified == []


async def test_a_merged_head_main_holds_is_a_match() -> None:
    sigs = FakeSignatures({PR_HEAD_GATED: DIGEST_NEW, "main": DIGEST_NEW})
    staged = await run_stage(FakePodman(labels=HEAD_LABELS), sigs, wanted=PR_HEAD)
    assert staged.candidate_promoted
    verdict = classify_revision(staged.candidate_revision, PR_HEAD, 10, service(), proof=staged.proof)
    assert verdict is Verdict.MATCH


async def test_without_a_gated_tag_staging_takes_the_latest_path() -> None:
    podman = FakePodman()
    sigs = FakeSignatures()
    staged = await run_stage(podman, sigs)
    assert not staged.candidate_gated
    # The candidate IS the registry's :latest: a release promoted it.
    assert staged.candidate_promoted
    assert sigs.resolves == [GATED_TAG, "latest"]
    assert sigs.verified == [(IMAGE, DIGEST_NEW, REPO)]
    assert podman.pulls == [PULL_NEW]
    assert staged.candidate_digest == DIGEST_NEW
    assert all(ref != f"{IMAGE}:latest" for _, ref in podman.tags)
    assert not podman.untags


async def test_neither_a_gated_tag_nor_latest_is_refused() -> None:
    podman = FakePodman()
    with pytest.raises(StageError, match="neither"):
        await run_stage(podman, FakeSignatures({}))
    assert podman.pulls == []
    no_candidate_tag(podman)


async def test_a_pull_failure_stops_staging() -> None:
    """Auth or network trouble must not read as success or fall back."""

    class Unauthorized(FakePodman):
        async def pull(self, reference: str) -> str:
            self.pulls.append(reference)
            raise PodmanError("unauthorized: access to the requested resource is not authorized")

    podman = Unauthorized()
    with pytest.raises(StageError, match="could not pull .*unauthorized"):
        await run_stage(podman)
    no_candidate_tag(podman)


async def test_a_registry_read_failure_is_a_refusal_not_a_crash() -> None:
    class Down(FakeSignatures):
        async def resolve(self, image: str, tag: str) -> str | None:
            raise SignatureError("registry unreachable")

    podman = FakePodman()
    with pytest.raises(StageError, match="registry unreachable"):
        await run_stage(podman, Down())
    assert podman.pulls == []


# ------------------------------------------------- the signature is the gate


async def test_an_unsigned_promoted_gated_image_is_refused() -> None:
    podman = FakePodman()
    with pytest.raises(StageError, match="no signature"):
        await run_stage(podman, FakeSignatures({GATED_TAG: DIGEST_NEW, "main": DIGEST_NEW}, signed=set()))
    assert podman.pulls == []
    no_candidate_tag(podman)


async def test_a_signature_by_the_wrong_key_is_refused() -> None:
    reason = "signature does not verify against the fleet key"
    sigs = FakeSignatures(
        {GATED_TAG: DIGEST_NEW, "main": DIGEST_NEW}, signed=set(), reasons={DIGEST_NEW: reason}
    )
    podman = FakePodman()
    with pytest.raises(StageError, match=reason):
        await run_stage(podman, sigs)
    assert podman.pulls == []
    no_candidate_tag(podman)


async def test_a_signature_for_another_repository_is_refused_and_the_repo_is_what_was_asked() -> None:
    class RepoChecked(FakeSignatures):
        async def verify(self, image: str, digest: str, repo: str) -> None:
            await super().verify(image, digest, repo)
            if repo != "crunchtools/someone-else":
                raise SignatureError(f"signed for crunchtools/someone-else, not {repo}")

    sigs = RepoChecked({GATED_TAG: DIGEST_NEW, "main": DIGEST_NEW})
    podman = FakePodman()
    with pytest.raises(StageError, match="not crunchtools/acquacotta"):
        await run_stage(podman, sigs)
    assert sigs.verified == [(IMAGE, DIGEST_NEW, service().repo)]
    assert podman.pulls == []
    no_candidate_tag(podman)


async def test_a_signed_promoted_image_with_the_wrong_revision_label_is_refused() -> None:
    podman = FakePodman(labels={OLD: OLD_REV, NEW: PR_HEAD})
    with pytest.raises(StageError, match="labelled"):
        await run_stage(podman, promoted_gated())
    assert podman.pulls == [PULL_NEW]  # it had to be pulled to be read
    no_candidate_tag(podman)


async def test_a_signed_promoted_image_with_no_revision_label_is_refused() -> None:
    podman = FakePodman(labels={OLD: OLD_REV})
    with pytest.raises(StageError, match="labelled"):
        await run_stage(podman, promoted_gated())
    no_candidate_tag(podman)


async def test_a_gated_tag_moved_between_resolve_and_pull_cannot_change_what_is_pulled() -> None:
    evil = "sha256:evil"
    podman = FakePodman(images={DIGEST_NEW: NEW, DIGEST_OTHER: evil})
    sigs = promoted_gated()

    def retag(tag: str) -> None:
        if tag == GATED_TAG:
            sigs.tags[GATED_TAG] = DIGEST_OTHER

    sigs.after_resolve = retag
    staged = await run_stage(podman, sigs)
    assert podman.pulls == [PULL_NEW]
    assert staged.candidate_digest == DIGEST_NEW
    assert staged.candidate_image_id == NEW
    assert sigs.verified == [(IMAGE, DIGEST_NEW, REPO)]


async def test_an_unsigned_latest_fallback_is_refused() -> None:
    podman = FakePodman()
    with pytest.raises(StageError, match="no signature"):
        await run_stage(podman, FakeSignatures({"latest": DIGEST_NEW}, signed=set()))
    assert podman.pulls == []
    no_candidate_tag(podman)
