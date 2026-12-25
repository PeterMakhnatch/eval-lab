from mixswarm.nd_rules import ARMS_5, COLD_ARMS, JOINS


def chance(value: float | None) -> str:
    if value is None:
        return "None"
    return "< 0.000001" if value < 0.000001 else str(round(value, 6))


def show_group(title: str, group: dict, units: int) -> None:
    print(f"\n{title}: {units} complete units")
    for arm, data in group["arms"].items():
        price = data["usd_for_each_net_bug"]
        print(
            f"{arm:<9} {data['units']} units, gained {data['gained']}, lost {data['lost']}, {data['extra_usd']:.2f} USD, units with gain {data['units_with_gain']}, "
            f"with loss {data['units_with_loss']}, USD for each net bug {'-' if price is None else f'{price:.2f}'}"
        )
    for pair in group["pairs"]:
        print(
            f"{pair['a']} against {pair['b']}: {pair['a_more']} more, {pair['b_more']} less, {pair['equal']} equal of {pair['units']} units, sign test p {chance(pair['sign_test_p'])}"
        )


def show_sequences(found: dict) -> None:
    print(
        f"\n2-step sequences: {found['cells']} matched cells\n{'sequence':<12} {'bugs':<12} {'USD':<8} USD for each bug"
    )
    for row in found["rows"]:
        price = f"{row['usd'] / row['bugs']:.2f}" if row["bugs"] else "-"
        print(
            f"{row['sequence']:<12} {row['bugs']} of {found['bugs_possible']:<7} {row['usd']:<8.2f} {price}"
        )


def show_two_by_two(found: dict) -> None:
    print(f"\n2 x 2 on {found['units']} complete design 3 units\n{'':<11} {'not told':<58} told")
    for chat in ("same chat", "new chat"):
        cells = [found["cells"][f"{chat}, {told}"] for told in ("not told", "told")]
        texts = [
            f"gained {data['gained']}, lost {data['lost']}, {data['extra_usd']:.2f} USD, units with gain {data['units_with_gain']}"
            for data in cells
        ]
        print(f"{chat:<11} {texts[0]:<58} {texts[1]}")


def show_tasks(rows: list[dict]) -> None:
    print("\nby task (complete units)")
    for row in rows:
        parts = [
            f"{arm} {row[arm]['units']}u +{row[arm]['gained']} -{row[arm]['lost']} {row[arm]['usd']:.2f} USD"
            for arm in ARMS_5
            if arm in row
        ]
        print(
            f"{row['task']:<10} {row['bugs']} bugs, {row['units']} units, first complete {row['first_complete_sum']} | "
            + " | ".join(parts)
        )


def show_plugins(table: dict) -> None:
    for number, design in table["designs"].items():
        texts = [
            row["plugin"] or "no key" for row in table["units"] if str(row["design"]) == number
        ]
        counts = ", ".join(f"{text}: {texts.count(text)} units" for text in sorted(set(texts)))
        print(f"design {number} plugin {design['plugin'] or '-'} ({counts or 'no units'})")


def show_replies(table: dict) -> None:
    found = table["summary"]["stopped_replies"]
    print(f"\nstopped replies: {found['replies']} in {found['units']} units")
    for model, data in found["by_model"].items():
        print(f"{model}: {data['replies']} in {data['chats_with']} of {data['chats']} chats")
    for row in table["units"]:
        if row["stopped_replies"] or len(row["reply_limits"]) > 1:
            print(
                f"{row['unit']}: {row['stopped_replies']} stopped, reply limits {row['reply_limits']}"
            )


def money(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def show_version_5(table: dict) -> None:
    summary = table["summary"]
    main, tasks = summary["primary"], summary["primary"]["by_task"]
    print(
        f"\nprimary pair, {main['pair']}: {main['units']} units, {main['more']} more, {main['less']} less, {main['equal']} equal, p {chance(main['p'])}; "
        f"by task: {tasks['tasks']} tasks, {tasks['more']} more, {tasks['less']} less, {tasks['equal']} equal, p {chance(tasks['p'])}"
    )
    for pair, data in summary["power"].items():
        print(
            f"power, {pair}: {data['units_without_ties']} units without ties, wins needed for p < 0.05: {data['wins_needed'] or 'not possible'}"
        )
    for kind, arm in JOINS.items():
        data = summary["join"][kind]
        print(
            f"join, {kind}: {data['units']} units, {arm} +{data['arm_gained']} {data['arm_usd']:.2f} USD, clean run and ideal join +{data['join_gained']:g} "
            f"{data['join_usd']:.2f} USD; {arm} more {data['more']}, less {data['less']}, equal {data['equal']}, p {chance(data['p'])}"
        )
    first = summary["arms"]["toldfirst"]
    print(
        f"toldfirst (same chat, told, no neutral nudge before it): {first['units']} units, +{first['gained']} -{first['lost']}, {first['extra_usd']:.2f} USD"
    )
    print(
        "cold cache USD (at most about): "
        + ", ".join(
            f"{arm} {summary['arms'][arm]['extra_usd']:.2f} -> {money(summary['arms'][arm]['usd_cold'])}"
            for arm in COLD_ARMS
        )
    )
    for model, rows in summary["depth"].items():
        parts = [
            f"{row['step']} {row['repaired_sum']} of {row['bugs_sum']} (+{row['gained']} -{row['lost']}, {row['usd']:.2f} USD, {row['units']}u)"
            for row in rows
        ]
        print(f"depth, {model}: {' > '.join(parts) or 'no chain'}")
    for arm, data in summary["repeats"].items():
        print(
            f"repeats, {arm}: {data['units']} units, differences {data['differences']}, mean {data['mean_difference']}"
        )


def show_push(title: str, block: dict) -> None:
    print(
        f"\npush chain, {title}: {block['units']} units, first complete {block['first_complete']} of {block['bugs_possible']}, end {block['end']}, "
        f"{block['extra_usd']:.2f} USD extra, USD for each net bug {money(block['usd_for_each_net_bug'])}"
    )
    for step in block["steps"] if block["units"] else ():
        print(
            f"  told message {step['message']}: {step['units']} units, +{step['gained']} -{step['lost']}, {step['repaired_sum']} repaired after it, {step['usd']:.2f} USD "
            f"(cold at most about {money(step['usd_cold'])}), {step['commands']} commands, {step['zero_commands']} chats with 0 commands"
        )


def show_version_6(table: dict) -> None:
    summary = table["summary"]
    show_push("all base models", summary["push"]["all"])
    for model, block in summary["push"]["by_base_model"].items():
        show_push(model, block)
    for row in table["units"]:
        if "push" in row:
            parts = [
                f"{part['at']} {len(part['repaired'])} (+{len(part['gained'])} -{len(part['lost'])}, {part['commands']} cmd, {part['usd']:.2f}{', told false' if part['told_false'] else ''})"
                for part in row["push"]
            ]
            print(
                f"  {row['unit']} {row['state']}: first {len(row['first_complete']['repaired']) if row['first_complete'] else '-'} > {' > '.join(parts) or '-'}"
            )
    print(f"toldfirst units by design: {summary['arms']['toldfirst']['units_by_design']}")
    check = summary["first_complete_check"]
    print(
        f"first completes with bugs left: {check['with_bugs_left']} of {check['first_completes']} ({check['in_lost_units']} of these in units that are lost)"
    )
    for row in summary["false_told"]:
        print(
            f"false told text: {row['unit']} message {row['message']}: {row['repaired_before']} > {row['repaired_after']} of {row['bugs']}, {row['repairs_lost']} lost, "
            f"{row['usd']:.2f} USD, {row['commands']} commands"
        )
    print(
        f"false told texts: {len(summary['false_told'])} ({summary['false_told_in_lost_units']} of these in units that are lost)"
    )
    print(
        "finished but not counted yet: "
        + ", ".join(
            f"{arm} {data['units']}u +{data['gained']} -{data['lost']} {data['usd']:.2f} USD"
            for arm, data in summary["arms_pending"].items()
            if data["units"]
        )
    )


def show(table: dict) -> None:
    summary = table["summary"]
    arms = tuple(summary["arms"])
    print(
        f"{'unit':<14} {'state':<18} {'first complete':<28} "
        + " ".join(f"{arm:<20}" for arm in arms)
    )
    for row in table["units"]:
        first = row["first_complete"]
        start = (
            f"{len(first['repaired'])} of {row['bugs']}, {first['usd']:.2f} USD, {first['commands_run']} cmd"
            if first
            else "-"
        )
        cells = []
        for arm in arms:
            data = row["branches"].get(arm)
            cells.append(
                f"+{len(data['gained'])} -{len(data['lost'])} {data['extra_usd']:.2f} USD {data['ending']}"
                if data
                else "-"
            )
        print(
            f"{row['unit']:<14} {row['state']:<18} {start:<28} "
            + " ".join(f"{cell:<20}" for cell in cells)
            + f" {row['note'] or ''}"
        )
    whole = [row["base_model"] for row in table["units"] if row["state"] == "complete"]
    show_group("all base models", summary, len(whole))
    for model, group in summary["by_base_model"].items():
        show_group(f"base {model}", group, whole.count(model))
    show_sequences(summary["sequences"])
    if table["version"] >= 3:
        show_two_by_two(summary["two_by_two"])
    if table["version"] >= 4:
        show_tasks(summary["by_task"])
        show_replies(table)
        print()
        show_plugins(table)
    if table["version"] >= 5:
        show_version_5(table)
    if table["version"] == 6:
        show_version_6(table)
    rest = [
        f"{row['unit']} {row['state']} ({row['note'] or 'steps are not ready'})"
        for row in table["units"]
        if row["state"] != "complete"
    ]
    print(f"\nnot complete: {', '.join(rest) or 'none'}")
