"""Category targets from school; credit from individual attendance evidence."""


def count(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        return int(value.strip())
    return None


def label(value):
    return str(value).split('|', 1)[-1].strip()


def category_statistics(raw, courses=None):
    """Use unique selected courses, never add penalties to school validCount.

    Missing coverage blocks enrollment instead of inventing a balance.
    """
    raw = raw if isinstance(raw, dict) else {}
    rows = []
    groups = raw.get('statistical')
    if isinstance(groups, dict):
        for group, categories in groups.items():
            if not isinstance(categories, dict):
                continue
            for key, item in categories.items():
                if not isinstance(item, dict):
                    continue
                category = label(key)
                required = count(item.get('assessmentCount'))
                selected = count(item.get('selectAssessmentCount'))
                matching = {str(c['id']) + '|' + c.get('course_start', ''): c
                            for c in courses or [] if c.get('category') == category}
                states = [c.get('outcome', 'unknown') for c in matching.values()]
                completed, failed, pending = (states.count(s) for s in ('completed', 'failed', 'pending'))
                unknown = states.count('unknown')
                coverage = courses is not None and selected is not None and len(states) >= selected
                school_completed = count(item.get('completeAssessmentCount'))
                # School completion totals do not include absence deductions.
                # They are informational, never an authority over local credit.
                known = required is not None and (required == 0 or (coverage and not unknown))
                reasons = []
                if required is None:
                    reasons.append('缺少分类要求')
                if selected is None:
                    reasons.append('缺少学校已选数量')
                elif not coverage:
                    reasons.append(f'缺少 {max(0, selected - len(states))} 门已选课程记录，请刷新')
                if unknown:
                    reasons.append(f'{unknown} 门课的学校考勤待核对')
                effective = completed - failed
                projected = effective + pending
                met = known and effective >= required
                remaining = max(0, required - projected) if known else None
                status = ('已达标' if met else '待完成课程已足够' if known and not remaining
                          else f'还需选 {remaining} 门' if known else '；'.join(reasons) + '，暂缓报名')
                rows.append({'category': category, 'group': label(group), 'key': str(key),
                             'required': required, 'selected': selected,
                             'completed': completed, 'failed': failed, 'pending': pending,
                             'unknown': unknown, 'school_completed': school_completed,
                             'effective': effective, 'projected': projected,
                             'known': known, 'met': met, 'remaining': remaining, 'status': status})
    for row in rows:
        if sum(other['category'] == row['category'] for other in rows) > 1:
            row.update(known=False, met=False, remaining=None, status='分类重复，暂停报名')
    return {'basis': 'attendance', 'basis_label': '有效 = 完成 − 不通过',
            'valid_count': count(raw.get('validCount')), 'rows': rows}


def enrollment_exclusion(category, summary, minimum_projected=None):
    matches = [r for r in summary['rows'] if r['category'] == str(category or '').strip()]
    if len(matches) != 1:
        return '缺少明确的分类要求，暂停报名'
    row = matches[0]
    if not row['known']:
        return '课程或出勤数据待核对，暂停报名'
    projected = row['projected'] if minimum_projected is None else max(row['projected'], minimum_projected)
    if row['required'] == 0 or projected >= row['required']:
        return '已达标' if row['met'] else '待完成课程已足够'
    return None
