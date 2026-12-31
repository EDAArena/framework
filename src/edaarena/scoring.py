"""Relative scores and portfolio aggregation from a benchmark's fixed measurements."""

from math import fsum, isfinite


def gain_points(change, basis):
    if not isfinite(change) or not isfinite(basis) or basis <= 0:
        raise ValueError('Expected a finite change and a positive fixed scale')
    return max(-100.0, 100 * (change / basis))


def cost_change(value, reference):
    """Unbounded cost reduction, with a hard gate for a zero target."""
    if reference == 0 and isfinite(value) and value >= 0:
        return 0.0 if value == 0 else -100.0
    if not isfinite(value) or not isfinite(reference) or reference <= 0:
        raise ValueError('Expected a finite cost and a positive historical target')
    return 100 * ((reference - value) / reference)


def cost_gain(value, reference):
    change = cost_change(value, reference)
    if reference == 0 or change >= -50:
        return change
    # Doubling the excess halves the remaining distance to -100. Matching
    # -100*d and -100+a/d in value and slope gives d=1/2 and a=25.
    excess = (value - reference) / reference
    return -100.0 + 25.0 / excess


def routing_costs(value, reference):
    # Only two zero-overflow routes are compared by timed wirelength.
    index = 0 if value[0] or reference[0] else 1
    return value[index], reference[index]


def constrained_area(frontier, reference):
    gains = []
    for limit, target in reference:
        area = min((size for level, size in frontier if level <= limit), default=None)
        gains.append(-100.0 if area is None else cost_gain(area, target))
    return fsum(gains) / len(gains)


def circuit_gain(value, reference):
    detected, total, vectors = value
    previous, faults, count = reference
    if total != faults or not 0 <= detected <= total or not 0 <= previous <= total or not total:
        raise ValueError('Expected the same nonempty fault list')
    if previous < faults:
        return gain_points(detected - previous, total)
    return cost_gain(vectors, count) if detected == total else -100.0


def case_gain(scale, index, value, reference):
    # Null cells are confirmed failures without a numeric contest fallback.
    # An explicit contest penalty (including zero credit) is already a number.
    if value is None or reference is None:
        if value is reference:
            return 0.0
        return -100.0 if value is None else 100.0
    method = scale['method']
    if method == 'cost':
        # The floorplanning contest reserves cost 10 for infeasible layouts.
        if value == scale.get('failureCost'):
            return -100.0
        return cost_gain(value, reference)
    if method == 'rate':
        return gain_points(value - reference, scale['denominator'])
    if method == 'frontier':
        return constrained_area(value, reference)
    if method == 'mapping':
        return 0.6 * cost_gain(value[0], reference[0]) + 0.4 * cost_gain(value[1], reference[1])
    if method == 'placement':
        seed = scale['initial'][index]
        terms = [(r - v) / b for v, r, b in zip(value, reference, seed, strict=True)]
        return gain_points(fsum(terms), len(terms))
    if method == 'atpg':
        return circuit_gain(value, reference)
    if method == 'routing':
        return cost_gain(*routing_costs(value, reference))
    raise ValueError(f'Unknown gain method {method}')


def case_weights(scale):
    if 'caseWeights' in scale:
        return scale['caseWeights']
    return [case['weight'] for case in scale['cases']]


def net_gain(scale, values, visible=None):
    """Score at the task's comparison level, before any outer average."""
    if values is None:
        if visible is not None:
            raise ValueError('Group scores require per-design measurements')
        return -100.0  # A measured whole-submission disqualification.
    history = scale['reference']
    cases = scale['cases']
    method = scale['method']
    if method == 'points':
        return gain_points(values - history, scale['denominator'])
    if method == 'trace':
        speed = fsum(-20.0 if v is None else 0.2 * cost_gain(v, r)
                     for v, r in zip(values[1:], history[1:], strict=True))
        return values[0] - history[0] + speed
    if len(values) != len(cases) or len(history) != len(cases):
        raise ValueError('Incomplete design measurements')
    group = [i for i, c in enumerate(cases) if visible is None or c['visible'] == visible]
    # For objectives with an explicit zero-credit fallback, dropping a
    # negative improvement must not be preferable to reporting it.
    if 'caseFloor' in scale:
        floor = scale['caseFloor']
        values = [max(v, floor) if v is not None else floor for v in values]
    if method == 'totalCost':
        if any(values[i] is None for i in group):
            return -100.0
        return cost_gain(fsum(values[i] for i in group), fsum(history[i] for i in group))
    if method == 'savings':
        saved = fsum(values[i] for i in group)
        baseline = fsum(history[i] for i in group)
        return gain_points(saved - baseline, baseline)

    # Keep every design's weight, including the -100 for a failed design.
    weights = case_weights(scale)
    scores = [case_gain(scale, i, values[i], history[i]) for i in group]
    # A uniform result, especially an all-failure floor, must be an exact
    # tie even when multiplying by fractional weights would round it up.
    if min(scores) == max(scores):
        mean = scores[0]
    else:
        total = fsum(weights[i] * score for i, score in zip(group, scores, strict=True))
        mean = max(-100.0, total / fsum(weights[i] for i in group))
    # Valid improvements can offset losses. Only the incomplete group is capped.
    if scale.get('partialCredit') and any(values[i] is None for i in group):
        return min(0.0, mean)
    return mean


def pattern_tie(times, history):
    """A counted design has correct, identical outputs and both clocks."""
    pairs = [(run, ref) for run, ref in zip(times, history, strict=True) if run is not None]
    result = dict(matched=len(pairs))
    if pairs:
        result['serialGain'] = 100 * fsum(1 - run[0] / ref[0] for run, ref in pairs) / len(history)
    if len(pairs) == len(history):
        efficiency = fsum(t[0] for t in times) / (8 * fsum(t[1] for t in times))
        if 0.6 < efficiency <= 1:
            result['efficiency'] = efficiency
    return result


def tie_values(scale, measured, valid):
    """Fixed secondary readings. A missing cost never participates in a sum."""
    order = scale['tieBreak']
    if 'matched' in order:
        return pattern_tie(measured['pairedTimes'], scale['pairedTimes'])
    values = measured['values']
    history = scale['reference']
    result = dict(valid=valid)
    if 'costRatio' in order and valid == len(history):
        result['costRatio'] = fsum(values) / fsum(history)
    if 'validGain' in order and valid:
        weights = case_weights(scale)
        # Use the full, fixed weight sum even when some designs are missing.
        terms = []
        for weight, value, reference in zip(weights, values, history, strict=True):
            if value is None:
                continue
            if scale['method'] == 'routing':
                value, reference = routing_costs(value, reference)
            terms.append(weight * cost_change(value, reference))
        result['validGain'] = fsum(terms) / fsum(weights)
    return result


def evaluate(scale, values):
    """A task result needs only the frozen scale and one solver's measurements."""
    result = dict(score=net_gain(scale, values))
    if {c['visible'] for c in scale['cases']} == {True, False}:
        result['segments'] = dict(visible=net_gain(scale, values, True),
                                  held=net_gain(scale, values, False))
    return result


def rank_scores(rows, order=()):
    def key(row):
        readings = row.get('tieBreak', {})
        # Missing tie readings occur only after a lower qualifying count,
        # or for a parallel efficiency outside the contest's eligible range.
        return (row['score'], *(readings.get(k, 0) * (-1 if k == 'costRatio' else 1) for k in order))

    scores = [key(row) for row in rows]
    for row in rows:
        value = key(row)
        row['rank'] = 1 + sum(s > value for s in scores)


MODEL_FAILURES = {"INVALID", "NO_OUTPUT", "NO_SUBMISSION", "CRASH", "CRASHED", "TIMEOUT", "TIMED_OUT"}


def check_numbers(value):
    if isinstance(value, list):
        for item in value:
            check_numbers(item)
    elif isinstance(value, dict):
        for item in value.values():
            check_numbers(item)
    elif value is not None and (type(value) not in (int, float) or not isfinite(value)):
        raise ValueError("Expected finite numeric measurements")


def score_measurements(task, measurement, valid):
    """Recompute a result from the numeric fields of a completed evaluation."""
    count = len(task.scored)
    if type(valid) is not int or not 0 <= valid <= count:
        raise ValueError("Invalid count of valid cases")
    scale = task.scale
    check_numbers(measurement)
    values = measurement["values"]
    if values is None:
        raise ValueError("Missing evaluation measurements")
    if scale["method"] not in ("trace", "points") and sum(v is not None for v in values) < valid:
        raise ValueError("A valid case is missing a measurement")
    result = evaluate(scale, values)
    if scale.get("tieBreak"):
        result["tieBreak"] = tie_values(scale, measurement, valid)
    check_numbers(result)
    return dict(result, valid=valid, cases=count, measurements=measurement)


def score(task, rows):
    """Score a complete submission. Incomplete or inconclusive records cannot enter a board."""
    by_case = {row["case_id"]: row for row in rows}
    if len(rows) != len(task.scored) or by_case.keys() != set(task.scored):
        raise ValueError(f"Expected every scored case exactly once for {task.name}")
    ordered = [by_case[name] for name in task.scored]
    for row in ordered:
        for verdict in (row, *row.get("solver_runs", {}).values()):
            if verdict["status"] not in MODEL_FAILURES and verdict["status"] != "VALID":
                raise ValueError(f"Inconclusive verdict for {task.name}/{row['case_id']}: {verdict['status']}")
            if verdict["status"] == "VALID":
                if verdict.get("legal") is False or verdict.get("spec_constraint_valid") is False:
                    raise ValueError("Valid verdict contradicts its constraints")
                check_numbers(verdict.get("objective"))
    scale = task.scale
    measurement = task.edition.measurements(task.spec, scale, ordered)
    valid = sum(r["status"] == "VALID" for r in ordered)
    if scale["method"] not in ("trace", "points"):
        for row, value in zip(ordered, measurement["values"], strict=True):
            if row["status"] == "VALID" and value is None:
                raise ValueError(f"Missing measurement for {task.name}/{row['case_id']}")
    return score_measurements(task, measurement, valid)


def leaderboard(edition, records):
    """Use only the intersection of completed tasks for each comparison."""
    models = {}
    for record in records:
        if record["version"] != edition.version or record["task"] not in edition.tasks:
            raise ValueError("Incompatible edition or task")
        name = record["model"]
        results = models.setdefault(name, {})
        if record["task"] in results:
            raise ValueError(f"Duplicate result for {name}/{record['task']}")
        value = record["score"]
        if type(value) not in (int, float) or not isfinite(value):
            raise ValueError("Incomplete task score")
        results[record["task"]] = value
    if not models:
        raise ValueError("Select at least one scored submission")
    shared = [t for t in edition.tasks if all(t in results for results in models.values())]
    if not shared:
        raise ValueError("Models share no completed tasks")
    weights = {t: edition.index["tasks"][t]["weight"] for t in shared}
    mass = fsum(weights.values())
    rows = []
    for model, results in models.items():
        total = fsum(weight * results[task] for task, weight in weights.items())
        rows.append({"model": model, "score": total / mass})
    rank_scores(rows)
    rows.sort(key=lambda row: (row["rank"], row["model"]))
    return {"version": edition.version, "tasks": shared, "rankings": rows}
