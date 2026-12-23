#!/usr/bin/env python3
"""Fix PR processing in repo_health_agent.py to review ALL PRs."""

with open('backend/apps/agents/repo_health_agent.py', 'rb') as f:
    content = f.read()

# Exact old string from the file (CRLF line endings)
old = b"""    elif pr_targets:
        uncached_targets: list[dict] = []
        for pr in pr_targets:
            pr_number = int(pr['number'])
            head_sha = _extract_head_sha(pr)
            cached = get_cached_pr_review(repo_full, pr_number, head_sha) if head_sha else None
            if cached:
                pr_reviews.append(cached)
                cached_pr_count += 1
            else:
                uncached_targets.append(pr)

        if uncached_targets:
            _report_progress(
                repo_id, job_id, progress_cb, 'calling_ai', 25,
                f'Reviewing {len(uncached_targets)} open PRs...', uid=uid,
            )
            completed = cached_pr_count
            for wave_start in range(0, len(uncached_targets), MAX_PR_CONCURRENCY):
                wave = uncached_targets[wave_start:wave_start + MAX_PR_CONCURRENCY]
                remaining_pr = pr_deadline - time.monotonic()
                if remaining_pr < 1.0:
                    for skipped_pr in uncached_targets[wave_start:]:
                        failed_prs.append({
                            'number': int(skipped_pr['number']),
                            'title': sanitize_inline_metadata(skipped_pr.get('title', ''), max_len=200),
                            'url': str(skipped_pr.get('html_url', '') or ''),
                            'author': sanitize_inline_metadata(
                                (skipped_pr.get('user') or {}).get('login', 'unknown'), max_len=100,
                            ) or 'unknown',
                            'error': 'Skipped to keep the health check within the time budget.',
                            'code': 'TIME_BUDGET_EXCEEDED',
                        })
                    break
                wave_timeout = max(1.0, min(MAX_PR_WAVE_TIMEOUT_SECONDS, remaining_pr))
                with ThreadPoolExecutor(max_workers=min(MAX_PR_CONCURRENCY, len(wave))) as executor:
                    futures = [
                        executor.submit(_review_single_pr, token, owner, repo_name, pr, chain_timeout=wave_timeout)
                        for pr in wave
                    ]
                    for future in as_completed(futures):
                        ok, entry = future.result()
                        if ok:
                            pr_reviews.append(entry)
                            ai_pr_success_count += 1
                        else:
                            failed_prs.append(entry)
                        completed += 1"""

# New string - change pr_targets to all_prs, and batch process with PR_BATCH_SIZE
new = b"""    elif all_prs:
        uncached_targets: list[dict] = []
        for pr in all_prs:
            pr_number = int(pr['number'])
            head_sha = _extract_head_sha(pr)
            cached = get_cached_pr_review(repo_full, pr_number, head_sha) if head_sha else None
            if cached:
                pr_reviews.append(cached)
                cached_pr_count += 1
            else:
                uncached_targets.append(pr)

        if uncached_targets:
            _report_progress(
                repo_id, job_id, progress_cb, 'calling_ai', 25,
                f'Reviewing {len(uncached_targets)} open PRs...', uid=uid,
            )
            completed = cached_pr_count
            # Process uncached PRs in batches of PR_BATCH_SIZE (5) per AI call
            for batch_start in range(0, len(uncached_targets), PR_BATCH_SIZE):
                batch = uncached_targets[batch_start:batch_start + PR_BATCH_SIZE]
                remaining_pr = pr_deadline - time.monotonic()
                if remaining_pr < 1.0:
                    for skipped_pr in uncached_targets[batch_start:]:
                        failed_prs.append({
                            'number': int(skipped_pr['number']),
                            'title': sanitize_inline_metadata(skipped_pr.get('title', ''), max_len=200),
                            'url': str(skipped_pr.get('html_url', '') or ''),
                            'author': sanitize_inline_metadata(
                                (skipped_pr.get('user') or {}).get('login', 'unknown'), max_len=100,
                            ) or 'unknown',
                            'error': 'Skipped to keep the health check within the time budget.',
                            'code': 'TIME_BUDGET_EXCEEDED',
                        })
                    break
                wave_timeout = max(1.0, min(MAX_PR_WAVE_TIMEOUT_SECONDS, remaining_pr))
                with ThreadPoolExecutor(max_workers=min(MAX_PR_CONCURRENCY, len(batch))) as executor:
                    futures = [
                        executor.submit(_review_single_pr, token, owner, repo_name, pr, chain_timeout=wave_timeout)
                        for pr in batch
                    ]
                    for future in as_completed(futures):
                        ok, entry = future.result()
                        if ok:
                            pr_reviews.append(entry)
                            ai_pr_success_count += 1
                        else:
                            failed_prs.append(entry)
                        completed += 1"""

if old in content:
    content = content.replace(old, new)
    with open('backend/apps/agents/repo_health_agent.py', 'wb') as f:
        f.write(content)
    print("Replacement successful")
else:
    print("Old string not found in binary content")
    # Debug: print what's at line 796
    idx = content.find(b'elif pr_targets:')
    if idx >= 0:
        print(f"Found at byte index {idx}")
        print(content[idx:idx+900])
    else:
        print("Target string not found at all")