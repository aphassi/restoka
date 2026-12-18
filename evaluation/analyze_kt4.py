"""Generate aggregate KT4 CSVs without publishing held-out case IDs."""
from pathlib import Path
import pandas as pd
from dashboard.data import FINAL, load, paths, read, samples


def measures(d):
    ttft = samples(d, "ttft")
    events = samples(d, "events")
    return dict(n=len(d), passed=d.passed.sum(), success=d.passed.mean(),
                accuracy=d.match.mean(), contract_pass=d.contract.eq("pass").mean(),
                unverified=d.contract.eq("unverified").sum(),
                refusal=d.action.eq("refuse").mean(), escalation=d.action.eq("escalate").mean(),
                tool_error=d.error_count.sum()/d.tools.sum() if d.tools.sum() else None,
                steps=d.steps.mean(), steps_p95=d.steps.quantile(.95),
                state=d.state_ok.mean(), multi=d.loc[d.multi,"passed"].mean(),
                p50=d.duration.median(), p95=d.duration.quantile(.95),
                event_p95=events.quantile(.95), ttft_p50=ttft.median(), ttft_p95=ttft.quantile(.95),
                ttft_n=len(ttft), calls=d.calls.sum(), unknown=d.unknown_cost.sum(),
                usd_known=d.known_cost.sum(), usd_per_task_known=d.known_cost.mean(),
                usd_per_pass_known=d.known_cost.sum()/d.passed.sum() if d.passed.sum() else None)


def aggregate(df, keys):
    return pd.DataFrame([{**dict(zip(keys, label)), **measures(group)}
                         for label, group in df.groupby(keys)])


def stability(df):
    rows = []
    for (split, agent), group in df.groupby(["split","agent"]):
        matrix = group.pivot(index="scenario", columns="repeat", values="passed")
        complete = matrix.dropna()
        multi = matrix.shape[1] > 1
        rows.append(dict(split=split, agent=agent, repeats=matrix.shape[1],
                         evaluated=len(complete), incomplete=len(matrix)-len(complete),
                         always_pass=complete.all(axis=1).sum() if multi else None,
                         always_fail=(~complete.any(axis=1)).sum() if multi else None,
                         unstable=(complete.nunique(axis=1)>1).sum() if multi else None))
    return pd.DataFrame(rows)


def main():
    df = load(FINAL)
    out = Path("reports/kt4")
    out.mkdir(exist_ok=True, parents=True)
    keys = ["split", "agent"]
    runs = aggregate(df, keys + ["repeat"])
    runs["precision"] = runs["recall"] = float("nan")
    for path in paths(FINAL):
        for run in read(path)["runs"]:
            mask = ((runs.split == path.parent.name) & (runs.agent == run["runner"])
                    & (runs.repeat == run["repeat"]))
            for metric in ("precision","recall"):
                runs.loc[mask,metric] = run["supplier_extraction"][metric]
    spread = (runs.melt(id_vars=keys+["repeat"]).groupby(keys+["variable"]).value
              .agg(["count","mean","std","min","max"]).reset_index())
    paired = []
    for (split, rep), group in df.groupby(["split","repeat"]):
        pairs = group.pivot(index="scenario", columns="agent", values="passed")
        if len(pairs.columns) == 2:
            a,b = pairs.baseline, pairs.llm
            paired.append(dict(split=split,repeat=rep,both=(a&b).sum(),baseline_only=(a&~b).sum(),
                               llm_only=(~a&b).sum(),neither=(~a&~b).sum()))
    for name, result in dict(comparison=aggregate(df,keys), repeats=runs, spread=spread,
                             stability=stability(df), paired=pd.DataFrame(paired)).items():
        result.to_csv(out / f"{name}.csv", index=False, float_format="%.8f")


if __name__ == "__main__":
    main()
