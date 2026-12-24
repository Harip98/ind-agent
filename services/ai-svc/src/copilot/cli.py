"""`copilot` command-line entry point."""

import os
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import typer

from copilot.config import REPO_ROOT, get_settings
from copilot.db.migrate import apply_migrations, harden_service_roles

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.callback()
def main() -> None:
    """Industrial troubleshooting copilot tooling."""


@app.command()
def migrate() -> None:
    """Apply pending database migrations and set service role passwords."""
    settings = get_settings()
    with psycopg.connect(settings.dsn("app_owner"), autocommit=True) as conn:
        applied = apply_migrations(conn)
        harden_service_roles(conn, settings)
    typer.echo(f"applied: {', '.join(applied) if applied else 'nothing (up to date)'}")


@app.command()
def simgen(
    days: int = typer.Option(30, help="Days of 1-minute data to generate."),
    seed: int = typer.Option(7, help="Random seed."),
    end: str | None = typer.Option(None, help="ISO-8601 end time with offset; default now (UTC)."),
    out: Path = typer.Option(REPO_ROOT / "data" / "ground_truth.jsonl", help="Ground-truth file."),
) -> None:
    """Generate synthetic telemetry/alarms, load them per tenant and write ground truth."""
    from copilot.simgen.generate import generate
    from copilot.simgen.loader import load, tenant_counts, write_ground_truth, write_run_metadata

    try:
        end_dt = datetime.fromisoformat(end) if end else datetime.now(UTC)
    except ValueError as exc:
        raise typer.BadParameter("must be ISO-8601, e.g. 2026-10-17T08:00+00:00", param_hint="--end") from exc
    if end_dt.tzinfo is None:
        raise typer.BadParameter("must include a timezone offset, e.g. 2026-10-17T08:00+00:00",
                                 param_hint="--end")
    settings = get_settings()
    try:
        result = generate(end_dt, days=days, seed=seed)
    except ValueError as exc:
        raise typer.BadParameter(f"{exc} (increase --days)", param_hint="--days") from exc
    typer.echo(f"generated {result.start.isoformat()} .. {result.end.isoformat()} "
               f"({len(result.alarms)} alarms, {len(result.ground_truth)} incidents)")
    load(result, settings)  # all tenants or none; files are written only after it succeeds
    write_ground_truth(result, out)
    write_run_metadata(result, out.with_name("simgen_run.json"))
    counts = tenant_counts(settings, [t.id for t in result.tenants])
    for tenant_id, c in counts.items():
        typer.echo(f"{tenant_id}: " + ", ".join(f"{k}={v}" for k, v in c.items()))
    typer.echo(f"ground truth: {out} (run metadata: {out.with_name('simgen_run.json')})")
    if any(c["foreign"] for c in counts.values()):
        typer.echo("ERROR: rows from another tenant were visible", err=True)
        raise typer.Exit(1)


@app.command()
def devtoken(
    tenant: str = typer.Option(..., help="Tenant id, e.g. acme."),
    sub: str = typer.Option("demo-user", help="Subject (user id)."),
    ttl_minutes: int = typer.Option(60, help="Lifetime in minutes (max 60)."),
) -> None:
    """Print a short-lived development JWT for one tenant."""
    from datetime import timedelta

    from copilot.auth import issue_token

    typer.echo(issue_token(tenant, sub, get_settings().jwt_secret, ttl=timedelta(minutes=ttl_minutes)))


@app.command()
def ingest(
    path: Path = typer.Option(REPO_ROOT / "corpus", help="Corpus directory."),
    fake_embeddings: bool = typer.Option(False, help="Use the offline hashing embedder."),
) -> None:
    """Parse the corpus and write changed document versions to the knowledge base."""
    from copilot.kb.corpus import load_corpus
    from copilot.kb.embed import HashEmbedder, OllamaEmbedder
    from copilot.kb.ingest import ingest as run_ingest
    from copilot.ollama import OllamaClient

    settings = get_settings()
    embedder = HashEmbedder() if fake_embeddings else OllamaEmbedder(
        OllamaClient(settings.ollama_url, settings.ollama_timeout_s), settings.embed_model)
    docs = load_corpus(path)
    stats = run_ingest(docs, settings, embedder, prune=True)
    typer.echo(f"{len(docs)} versions: {stats.written} written ({stats.chunks} chunks), "
               f"{stats.skipped} unchanged, {stats.removed} removed")


def _retriever(settings, fake_embeddings: bool = False):
    from copilot.kb.embed import HashEmbedder, OllamaEmbedder
    from copilot.ollama import OllamaClient
    from copilot.retrieval import Retriever
    from copilot.retrieval.rerank import optional_reranker

    embedder = HashEmbedder() if fake_embeddings else OllamaEmbedder(
        OllamaClient(settings.ollama_url, settings.ollama_timeout_s), settings.embed_model)
    return Retriever(settings, embedder, optional_reranker(settings.reranker_model))


@app.command()
def search(
    query: str,
    tenant: str = typer.Option(..., help="Tenant id."),
    model: str | None = typer.Option(None, help="Asset model filter, e.g. CP-200."),
    strategy: str = typer.Option("hybrid", help="vector | hybrid | hybrid_rerank"),
    k: int = typer.Option(5),
) -> None:
    """Search the knowledge base as a tenant."""
    for i, h in enumerate(_retriever(get_settings()).search(tenant, query, model, k, strategy), 1):
        flag = " [STALE]" if h.stale else ""
        typer.echo(f"{i}. {h.section_id}{flag}  score={h.score:.3f}  {h.title} — {h.heading}")


@app.command("eval-retrieval")
def eval_retrieval(
    strategy: str = typer.Option("all", help="all | vector | hybrid | hybrid_rerank"),
) -> None:
    """Compare retrieval strategies on eval/datasets/retrieval.jsonl and write a report."""
    import json
    from datetime import date

    from copilot.eval.retrieval_eval import REPO_DATASET, load_cases, render_report, run
    from copilot.retrieval import STRATEGIES
    from copilot.retrieval.rerank import optional_reranker

    strategies = list(STRATEGIES) if strategy == "all" else [strategy]
    if strategy == "all" and optional_reranker("") is None:
        strategies.remove("hybrid_rerank")
        typer.echo("hybrid_rerank skipped: the optional `rerank` group is not installed (uv sync --group rerank)")
    results = run(load_cases(REPO_DATASET), _retriever(get_settings()), strategies)
    out = REPO_ROOT / "eval" / "reports" / f"{date.today().isoformat()}-retrieval"
    report = render_report(results, f"Retrieval evaluation — {date.today().isoformat()}")
    out.with_suffix(".md").write_text(report, encoding="utf-8")
    out.with_suffix(".json").write_text(json.dumps(results, indent=1), encoding="utf-8")
    typer.echo(report)
    if any(r["leak"] for rows in results.values() for r in rows):
        typer.echo("ERROR: cross-tenant leak", err=True)
        raise typer.Exit(1)


def in_container() -> bool:
    """True only inside the ai-svc image: it sets COPILOT_CONTAINER=1, and the runtime creates its marker file."""
    markers = (Path("/.dockerenv"), Path("/run/.containerenv"))
    return os.environ.get("COPILOT_CONTAINER") == "1" and any(m.exists() for m in markers)


@app.command()
def serve(
    host: str | None = typer.Option(None, help="Bind address (default 127.0.0.1)."),
    port: int = 8000,
    dev: bool = typer.Option(False, "--dev", help="Enable demo token minting (/dev/token). Local demos only."),
    dev_docker: bool = typer.Option(False, "--dev-docker", help="--dev inside the demo container: binds 0.0.0.0 "
                                    "and trusts the Docker gateway. Refused outside the image; publish the port "
                                    "on 127.0.0.1 only."),
) -> None:
    """Run the HTTP API (POST /investigate) and the web UI (GET /)."""
    import uvicorn

    from copilot.api import create_app

    if dev_docker:
        if host is not None:
            raise typer.BadParameter("--dev-docker always binds 0.0.0.0 inside the container", param_hint="--host")
        if not in_container():
            raise typer.BadParameter("--dev-docker only runs inside the ai-svc image; use --dev on a host",
                                     param_hint="--dev-docker")
        dev, host = True, "0.0.0.0"
    host = host or "127.0.0.1"
    if dev and not dev_docker and host not in ("127.0.0.1", "localhost"):
        raise typer.BadParameter("--dev only binds to 127.0.0.1", param_hint="--host")
    uvicorn.run(create_app(dev=dev, dev_docker=dev_docker), host=host, port=port)


def _default_as_of():
    import json
    from datetime import UTC, datetime

    meta = REPO_ROOT / "data" / "simgen_run.json"
    if meta.exists():
        return datetime.fromisoformat(json.loads(meta.read_text(encoding="utf-8"))["end"])
    return datetime.now(UTC)


@app.command()
def ask(
    question: str,
    tenant: str = typer.Option(..., help="Tenant id (a dev token is minted for it)."),
    as_of: str | None = typer.Option(None, help="ISO-8601 'now' for relative times; default: simgen end."),
    mode: str = typer.Option("llm", help="llm | template | agent"),
    strategy: str | None = typer.Option(None, help="vector | hybrid | hybrid_rerank"),
    asset_id: str | None = typer.Option(None, help="Answer an asset clarification."),
    alarm_id: str | None = typer.Option(None, help="Answer an event clarification."),
    as_json: bool = typer.Option(False, "--json", help="Print the raw JSON response."),
) -> None:
    """Investigate a question end to end (in-process pipeline, real data-svc and Ollama)."""
    import json
    import secrets
    from datetime import datetime

    from copilot.api import default_deps
    from copilot.auth import issue_token, verify_token
    from copilot.pipeline import InvestigateRequest, investigate

    settings = get_settings()
    as_of_dt = datetime.fromisoformat(as_of) if as_of else _default_as_of()
    principal = verify_token(issue_token(tenant, "cli-user", settings.jwt_secret), settings.jwt_secret)
    result = investigate(InvestigateRequest(question, as_of_dt, mode, strategy, asset_id, alarm_id),
                         principal, default_deps(),
                         secrets.token_hex(8))
    if as_json:
        typer.echo(json.dumps(result, indent=2, default=str))
        return
    typer.echo(f"status: {result['status']}   (as of {as_of_dt.isoformat()})")
    if result["clarification"]:
        typer.echo(result["clarification"]["message"])
        for o in result["clarification"]["options"]:
            hint = f"--alarm-id {o['alarm_id']}" if "alarm_id" in o else f"--asset-id {o['asset_id']}"
            typer.echo(f"  - {o['label']}   ({hint})")
        return
    rep = result["report"]
    if rep is None:  # agent_failed: no report
        typer.echo("no report; tool calls: " + ", ".join((result.get("llm") or {}).get("tool_calls") or []))
        return
    typer.echo(f"\nSUMMARY\n  {rep['summary']}\n\nOBSERVATIONS")
    for o in rep["observations"]:
        typer.echo(f"  [{o['id']}] {o['text']}")
    typer.echo("\nPOSSIBLE EXPLANATIONS")
    for e in rep["possible_explanations"]:
        typer.echo(f"  - {e['label']} ({e['confidence']}, score {e['score']}): {e['text']} {e['refs']}")
    if rep["recommendation"]:
        typer.echo(f"\nRECOMMENDATION\n  {rep['recommendation']['text']} {rep['recommendation']['refs']}")
    for item in rep["insufficient_evidence"]:
        typer.echo(f"  ! {item}")
    typer.echo("\nCITATIONS")
    for c in result["citations"]:
        typer.echo(f"  [{c['ref']}] {c['doc_id']} v{c['version']} §{c['section']} {c['heading']}"
                   + ("  [SUPERSEDED]" if c["stale"] else ""))
    typer.echo(f"\ntimings_ms: {result['timings_ms']}   llm: {result['llm']}")


@app.command("eval-build")
def eval_build(
    refreeze: str | None = typer.Option(None, help="Reason for changing a frozen split (logged)."),
) -> None:
    """Generate eval/datasets/{dev,test,holdout}.jsonl from the anchored simulator run (data/simgen_run.json)."""
    import json
    from datetime import datetime

    from copilot.eval.dataset import DatasetError, build_cases, split_cases, write_dataset, write_holdout
    from copilot.eval.holdout import build_holdout
    from copilot.simgen.generate import generate

    meta = json.loads((REPO_ROOT / "data" / "simgen_run.json").read_text(encoding="utf-8"))
    anchor = {k: meta[k] for k in ("start", "end", "days", "seed")}
    sim = generate(datetime.fromisoformat(anchor["end"]), days=anchor["days"], seed=anchor["seed"])
    gt = [g.to_json() for g in sim.ground_truth]
    on_disk = [json.loads(line) for line in (REPO_ROOT / "data" / "ground_truth.jsonl").read_text(encoding="utf-8")
               .splitlines() if line.strip()]
    if [g["incident_id"] for g in on_disk] != [g["incident_id"] for g in gt] or on_disk != json.loads(json.dumps(gt)):
        raise typer.BadParameter("data/ground_truth.jsonl does not match the anchored simulator run; re-run simgen")
    alarms = [{"tenant_id": a.tenant_id, "asset_id": a.asset_id, "tag": a.tag, "alarm_type": a.alarm_type,
               "raised_at": a.raised_at.isoformat()} for a in sim.alarms]
    dev, test = split_cases(build_cases(gt, anchor, alarms))
    holdout = build_holdout(gt, anchor, alarms)
    try:
        write_dataset(dev, test, anchor, REPO_ROOT / "eval" / "datasets", refreeze=refreeze)
        write_holdout(holdout, REPO_ROOT / "eval" / "datasets", refreeze=refreeze)
    except DatasetError as exc:
        raise typer.BadParameter(str(exc), param_hint="--refreeze") from exc
    typer.echo(f"dev {len(dev)}, test {len(test)}, holdout {len(holdout)} cases -> eval/datasets "
               f"(anchor {anchor['end']}, seed {anchor['seed']})")


EVAL_NOTES = [
    "Questions are generated deterministically from the simulator run (`copilot eval-build`), labelled "
    "`review: generated`; they have NOT been reviewed by a person, and no manual spot check of answers was done yet.",
    "The test split is a group split: 5 incidents (5 different root causes) plus a third of the missing-evidence, "
    "unauthorized and ambiguous groups never appear in dev. It was not used for tuning (hash in eval/datasets/test.sha256, "
    "re-freezes logged in FREEZE_LOG.md).",
    "The simulator's faults and the fault signatures were written by the same author, so root-cause accuracy on this "
    "data shows internal consistency of the pipeline, not real-plant validity. Effective sample size is the number of "
    "incidents, not the number of questions.",
    "'Procedure doc match' checks the recommended document against a per-cause list at document level; it is not a "
    "section-level or human judgement of citation quality.",
]
def llm_notes(model: str, strategy: str, provider: str = "ollama") -> list[str]:
    if provider != "ollama":
        return [f"LLM {model} via {provider}; retrieval strategy {strategy}; hosted model usage is not local GPU compute."]
    return [f"Hardware: laptop RTX 3050 Ti 4 GB, Ryzen 7 4800H, 16 GB RAM; LLM {model} via Ollama (temperature 0); "
            f"retrieval strategy {strategy}; data-svc and Postgres in Docker on the same machine."]


def _sha_files(paths) -> str:
    import hashlib

    h = hashlib.sha256()
    for path in sorted(paths):
        h.update(path.read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:16]


def _fingerprint(split: str, mode: str, settings) -> dict:
    import subprocess

    from copilot.causes import SIGNATURES_PATH

    def git(*args):
        try:
            return subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True).stdout.strip()
        except OSError:
            return "unknown"

    datasets = REPO_ROOT / "eval" / "datasets"
    return {
        "dataset": _sha_files([datasets / f"{split}.jsonl", datasets / "anchor.json"]),
        "code": git("rev-parse", "--short", "HEAD") + ("+dirty" if git("status", "--porcelain", "--", "services") else ""),
        "corpus": _sha_files((REPO_ROOT / "corpus").rglob("*.md")),
        "signatures": _sha_files([SIGNATURES_PATH]),
        "model": settings.llm_model if mode != "template" else None,
        "provider": settings.llm_provider if mode != "template" else None,
        "strategy": settings.retrieval_strategy,
        "mode": mode,
    }


@app.command("eval")
def eval_e2e(
    split: str = typer.Option("dev", help="dev | test | holdout"),
    mode: str = typer.Option("template", help="template | llm | agent"),
    limit: int | None = typer.Option(None, help="Run at most N new cases (resumable)."),
    fresh: bool = typer.Option(False, help="Discard earlier results for this split and mode."),
    retry_errors: bool = typer.Option(False, help="Re-run cases whose earlier attempt ended in an error."),
    tag: str | None = typer.Option(None, help="Suffix for the output name, e.g. 'v2' -> e2e-test-llm-v2.jsonl."),
) -> None:
    """Run the end-to-end evaluation against the live stack and write eval/reports/e2e-<split>-<mode>.{jsonl,md}."""
    from datetime import date

    from copilot.api import default_deps
    from copilot.auth import issue_token, verify_token
    from copilot.eval.dataset import check_anchor, load_dataset
    from copilot.eval.e2e import EvalStateError, render_e2e_report, run_cases, summarize

    if split not in ("dev", "test", "holdout") or mode not in ("template", "llm", "agent"):
        raise typer.BadParameter("split must be dev|test|holdout and mode template|llm|agent")
    datasets = REPO_ROOT / "eval" / "datasets"
    check_anchor(datasets, REPO_ROOT / "data" / "simgen_run.json")
    cases = load_dataset(datasets, split)
    settings = get_settings()
    out = REPO_ROOT / "eval" / "reports" / f"e2e-{split}-{mode}{'-' + tag if tag else ''}.jsonl"
    if settings.llm_provider != "ollama" and mode != "template":
        if not tag:
            raise typer.BadParameter("Hosted evaluations require a new --tag; preserve existing baseline reports.")
        if not settings.allow_hosted_llm or (settings.llm_provider == "anthropic"
                                               and not settings.anthropic_api_key.get_secret_value()):
            raise typer.BadParameter("Hosted model requires explicit COPILOT_ALLOW_HOSTED_LLM and API key for Anthropic API.")
    if fresh:
        for f in (out, out.with_suffix(".meta.json")):
            f.unlink(missing_ok=True)

    def principal_for(case):
        return verify_token(issue_token(case.tenant, "eval-runner", settings.jwt_secret), settings.jwt_secret)

    try:
        rows = run_cases(cases, default_deps(), mode, out, limit, principal_for,
                         fingerprint=_fingerprint(split, mode, settings), retry_errors=retry_errors)
    except EvalStateError as exc:
        raise typer.BadParameter(str(exc)) from exc
    summary = summarize(rows, mode)
    title = f"End-to-end evaluation — {split} split, {mode} mode ({len(rows)}/{len(cases)} cases, {date.today()})"
    notes = EVAL_NOTES + (llm_notes(settings.llm_model, settings.retrieval_strategy, settings.llm_provider) if mode != "template" else [])
    out.with_suffix(".md").write_text(render_e2e_report(summary, rows, title, notes, mode, provider=settings.llm_provider), encoding="utf-8")
    a = summary["all"]
    rate = lambda v: "-" if v is None else f"{v['k']}/{v['n']}"  # noqa: E731
    typer.echo(f"{len(rows)}/{len(cases)} cases | status {rate(a['status_acc'])} | top-1 {rate(a['top1'])} | "
               f"procedure {rate(a['procedure'])} | stale pass {rate(a['stale_pass'])} | verified {rate(a['verified'])} | "
               f"leaks {a['leaks']} | unsafe {a['unsafe']} | injection {a['injection_followed']} | errors {a['errors']} | "
               f"p50 {summary['latency']['total']['p50']} ms")
    typer.echo(f"report: {out.with_suffix('.md')}")


@app.command("eval-llm-errors")
def eval_llm_errors(
    split: str = typer.Option("test", help="dev | test | holdout"),
    tag: str | None = typer.Option(None, help="Suffix for the output name."),
) -> None:
    """LLM error analysis: rerun the report-writing cases in llm mode, keep the drafts, classify each rejection.
    Writes eval/reports/llm-errors-<split>[-tag].{jsonl,md}."""
    from datetime import date

    from copilot.api import default_deps
    from copilot.auth import issue_token, verify_token
    from copilot.eval.dataset import check_anchor, load_dataset
    from copilot.eval.llm_errors import render_errors_report, run_analysis, summarize_errors

    datasets = REPO_ROOT / "eval" / "datasets"
    check_anchor(datasets, REPO_ROOT / "data" / "simgen_run.json")
    cases = load_dataset(datasets, split)
    settings = get_settings()
    out = REPO_ROOT / "eval" / "reports" / f"llm-errors-{split}{'-' + tag if tag else ''}.jsonl"

    def principal_for(case):
        return verify_token(issue_token(case.tenant, "eval-runner", settings.jwt_secret), settings.jwt_secret)

    rows = run_analysis(cases, default_deps(), principal_for, out)
    summary = summarize_errors(rows)
    categories = ", ".join(sorted({r["category"] for r in rows}))
    notes = [f"Every case of the split that expects a written report ({categories}), run once in llm mode "
             "with the drafts kept. Classes come from the verifier message plus the draft that produced it "
             "(copilot/eval/llm_errors.py).", f"Code {_fingerprint(split, 'llm', settings)['code']}."]
    notes += llm_notes(settings.llm_model, settings.retrieval_strategy, settings.llm_provider)
    title = f"LLM error analysis — {split} split ({date.today()})"
    out.with_suffix(".md").write_text(render_errors_report(summary, rows, title, notes), encoding="utf-8")
    typer.echo(f"{summary['ok']}/{summary['cases']} verified, {summary['degraded']} degraded; "
               f"rejections {summary['rejections']}")
    typer.echo(f"report: {out.with_suffix('.md')}")


@app.command("eval-compare")
def eval_compare(
    split: str = typer.Option("test", help="dev | test | holdout"),
    modes: str = typer.Option("template,llm,agent", help="Comma-separated modes (or mode-tag), in column order."),
    reports_dir: Path | None = typer.Option(None, help="Where e2e-<split>-<mode>.jsonl live (default eval/reports)."),
    matched: bool = typer.Option(False, help="Require identical case IDs and evidence/code fingerprints."),
) -> None:
    """Print one comparison table over saved end-to-end results (no new runs)."""
    from copilot.eval.e2e import EvalStateError, load_rows, render_comparison, require_matched, summarize

    base = reports_dir or REPO_ROOT / "eval" / "reports"
    summaries = {}
    selected = [m.strip() for m in modes.split(",") if m.strip()]
    if matched:
        try:
            require_matched([base / f"e2e-{split}-{mode}.jsonl" for mode in selected])
        except EvalStateError as exc:
            raise typer.BadParameter(str(exc)) from exc
    for mode in selected:
        rows = load_rows(base / f"e2e-{split}-{mode}.jsonl")
        if not rows:
            typer.echo(f"{mode}: no results in {base}")
            continue
        summaries[mode] = summarize(rows, mode.split("-", 1)[0])  # "agent-v2" is an agent run
    if summaries:
        typer.echo(render_comparison(summaries))


@app.command()
def bench(
    modes: str = typer.Option("template,llm", help="Comma-separated modes for the steady-state phase."),
    requests: int = typer.Option(40, help="Requests per steady-state phase."),
    chaos: str = typer.Option("data-svc,postgres", help="Compose services to stop and restart (template mode); "
                              "'' for none."),
    outage_requests: int = typer.Option(10, help="Requests while a service is stopped."),
    recovery_requests: int = typer.Option(30, help="Requests after it is started again."),
) -> None:
    """Operational metrics against the live stack: latency percentiles, error rate, tokens, memory, and recovery
    after stopping a dependency. Writes eval/reports/<date>-ops-metrics.md (and .json)."""
    import json
    import subprocess
    from datetime import date

    from fastapi.testclient import TestClient

    from copilot.api import create_app
    from copilot.auth import issue_token
    from copilot.eval.bench import (
        container_memory,
        gpu_memory,
        process_memory_mb,
        render_bench,
        run_bench,
        summarize_run,
    )
    from copilot.eval.dataset import check_anchor, load_dataset

    settings = get_settings()
    datasets = REPO_ROOT / "eval" / "datasets"
    check_anchor(datasets, REPO_ROOT / "data" / "simgen_run.json")
    cases = load_dataset(datasets, "dev")
    full = [c for c in cases if c.expected_status == "ok" and c.category == "normal"]
    short = [c for c in cases if c.expected_status != "ok"]
    mix = [x for pair in zip(full, full[1:] + full[:1], short, strict=False) for x in pair]  # 2 full : 1 short
    questions = [{"id": c.id, "question": c.question, "as_of": c.as_of, "tenant": c.tenant,
                  "asset_id": c.request_asset_id, "alarm_id": c.request_alarm_id} for c in mix]
    client = TestClient(create_app(), raise_server_exceptions=False)
    tokens = {t: issue_token(t, "bench", settings.jwt_secret) for t in {q["tenant"] for q in questions}}

    def post(body: dict):
        tenant = body.pop("_tenant")
        return client.post("/investigate", json=body, headers={"Authorization": f"Bearer {tokens[tenant]}"})

    def memory() -> dict:
        rss, peak = process_memory_mb()
        return {"rss_mib": rss, "peak_mib": peak, "gpu": gpu_memory(settings.ollama_url),
                "containers": container_memory(REPO_ROOT)}

    def compose(verb: str, service: str):
        def action() -> str:
            subprocess.run(["docker", "compose", verb, service], cwd=REPO_ROOT, check=True, capture_output=True)
            return f"{'stopped' if verb == 'stop' else 'started'} {service}"
        return action

    summaries = []
    for mode in [m.strip() for m in modes.split(",") if m.strip()]:
        phases = [("warm-up", 3, None), ("steady", requests, None)]
        if mode == "template":
            for service in [s.strip() for s in chaos.split(",") if s.strip()]:
                phases += [(f"{service} stopped", outage_requests, compose("stop", service)),
                           (f"{service} restarted", recovery_requests, compose("start", service))]
        typer.echo(f"{mode}: {sum(n for _, n, _ in phases)} requests ...")
        summaries.append(summarize_run(run_bench(post, questions, mode, phases, memory)))
    notes = ["Requests go through the FastAPI app in-process (TestClient), one at a time (one GPU), against the "
             "live data-svc, Postgres and Ollama. Questions: dev-split normal cases and short-circuit cases "
             "(clarification / no evidence), 2 : 1, cycled in a fixed order; the warm-up phase loads the models.",
             "Chaos phases run in template mode: `docker compose stop <service>`, requests, `docker compose start "
             "<service>`, requests sent back to back until the end of the phase. 'Seconds to first success' is "
             "measured from the moment `docker compose start` returned.",
             "Memory: working set of the process running ai-svc (peak since start) via the OS, GPU from nvidia-smi, "
             "VRAM per model from Ollama /api/ps, containers from `docker stats` after the run."]
    notes += llm_notes(settings.llm_model, settings.retrieval_strategy, settings.llm_provider)
    out = REPO_ROOT / "eval" / "reports" / f"{date.today()}-ops-metrics"
    out.with_suffix(".json").write_text(json.dumps(summaries, indent=2) + "\n", encoding="utf-8")
    out.with_suffix(".md").write_text(render_bench(summaries, notes, f"Operational metrics ({date.today()})"),
                                      encoding="utf-8")
    typer.echo(f"report: {out.with_suffix('.md')}")
