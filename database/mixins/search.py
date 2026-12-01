"""User search: token search, pages, counts and saved searches."""

import asyncio
import logging
from itertools import zip_longest
from bson.objectid import ObjectId
from database.local_state import local_state, stable_cache_key
from database.limits import SEARCH_COUNT_CAP
from database.search_text import (
    _fuzzy_query_identity,
    _is_optional_search_token,
    deduplicate_search_results,
    rank_search_results,
    search_tokens_for_name,
)

logger = logging.getLogger("database.db")


def _words_in_order(tokens, file_name) -> bool:
    """The search words appear in the name in the order typed, so a search for
    "breaking bad s01e01" does not trail with "The Bad Guys Breaking In S01E01"."""
    remaining = iter(search_tokens_for_name(str(file_name or "")))
    return all(token in remaining for token in tokens)


class SearchMixin:
    async def _indexed_token_search(self, token_groups, max_results, cursor=None, *, failed=None):
        """Search indexed tokens with a per-shard keyset cursor.

        No user query scans ``file_name`` and no Mongo cursor calls ``skip``.
        Each continuation supplies the last ``_id`` observed on every shard,
        so work remains proportional to the requested page instead of the
        number of earlier results. ``failed`` (a list) collects the shards
        that did not answer.
        """
        filters = [{"search_tokens": {"$all": list(dict.fromkeys(group))}} for group in token_groups if group]
        if not filters:
            return [], None
        base_filter = filters[0] if len(filters) == 1 else {"$or": filters}
        limit = max_results + 1
        cursor = cursor if isinstance(cursor, dict) else {}

        async def _search_cluster(index, col):
            try:
                filter_mongo = dict(base_filter)
                raw_after = cursor.get(str(index))
                if raw_after:
                    try:
                        filter_mongo["_id"] = {"$lt": ObjectId(str(raw_after))}
                    except Exception:
                        logger.warning("Ignored malformed search cursor for Cluster %s", index + 1)
                # A cold/unindexed Atlas shard must not make every healthy
                # shard wait five or thirty seconds. Mongo gets its own time
                # budget and asyncio provides a hard client-side ceiling.
                # The reference implementation does not impose a MongoDB
                # deadline. Keep a bounded budget for fault isolation, but
                # allow enough time for the largest Atlas shard to complete
                # an ordered multi-word scan (measured at roughly 4 seconds).
                async with asyncio.timeout(4.0):
                    mongo_cursor = (
                        col.find(filter_mongo, {"search_tokens": 0, "language_tags": 0})
                        .sort("_id", -1).limit(limit).max_time_ms(3000)
                    )
                    documents = [doc async for doc in mongo_cursor]
                    self.mark_shard_reachable(index, "search_ok")
                    return index, documents
            except TimeoutError:
                logger.warning(
                    "Indexed search Cluster %s skipped after the 4s latency budget",
                    index + 1,
                )
                if failed is not None:
                    failed.append(index)
                return index, []
            except Exception as e:
                # A secondary cluster outage should degrade result coverage,
                # not take the entire search feature down.
                if failed is not None:
                    failed.append(index)
                self.mark_shard_error(index, e)
                logger.warning(
                    "Indexed search Cluster %s failed error_type=%s",
                    index + 1,
                    type(e).__name__,
                )
                return index, []

        readable = self.readable_shard_indices()
        cluster_results = await asyncio.gather(
            *[_search_cluster(index, self.file_cols[index]) for index in readable]
        )
        merged = sorted(
            (
                (document["_id"], index, document)
                for index, shard_documents in cluster_results
                for document in shard_documents
            ),
            key=lambda item: item[0],
            reverse=True,
        )
        consumed = merged[:max_results]
        next_cursor = dict(cursor)
        for _, index, document in consumed:
            next_cursor[str(index)] = str(document["_id"])
        # Rows Telegram refused (needs_rebind) stay hidden until a rebind run.
        files = deduplicate_search_results(
            [document for _, _, document in consumed if not document.get("needs_rebind")]
        )
        has_more = len(merged) > len(consumed) or any(
            len(shard_documents) > max_results
            for _, shard_documents in cluster_results
        )
        return files[:max_results], next_cursor if has_more else None

    async def _get_search_page_uncached(self, query, max_results=40, cursor=None):
        """The page, marked ``incomplete`` when a cluster did not answer."""
        failed = []
        page = await self._find_search_page(query, max_results, cursor, failed)
        return {**page, "incomplete": True} if failed else page

    async def _find_search_page(self, query, max_results, cursor, failed):
        """Use indexed Mongo candidates followed by fuzzy title ranking."""
        if isinstance(query, list):
            token_groups = [search_tokens_for_name(str(item))[:12] for item in query if str(item).strip()]
            results, next_cursor = await self._indexed_token_search(
                token_groups, max_results, cursor, failed=failed
            )
            return {"results": results, "next_cursor": next_cursor}

        query = query.strip()
        if not query:
            return {"results": [], "next_cursor": None}
        words = search_tokens_for_name(query)[:12]
        if not words:
            return {"results": [], "next_cursor": None}
        candidate_limit = max(80, max_results * 2)

        candidates, next_cursor = await self._indexed_token_search(
            [words], candidate_limit, cursor, failed=failed
        )
        ranked = rank_search_results(query, candidates, max_results)
        if ranked or cursor:
            return {"results": ranked, "next_cursor": next_cursor, "tokens": words}

        # Real libraries are inconsistent about release metadata. The
        # reference query is always attempted first; if it misses, retry the
        # same ordered search after removing only optional year/language/
        # quality tokens. Title, season and episode words are never relaxed.
        title_words = [word for word in words if not _is_optional_search_token(word)]
        if title_words and title_words != words:
            candidates, next_cursor = await self._indexed_token_search(
                [title_words], candidate_limit, cursor, failed=failed
            )
            ranked = rank_search_results(query, candidates, max_results)
            if ranked:
                return {"results": ranked, "next_cursor": next_cursor, "tokens": title_words}

        # Typo fallback: RapidFuzz compares against the compact catalog of
        # unique visible titles, then Mongo performs the normal precise lookup
        # for the corrected title. No fuzzy scan ever touches all file rows.
        query_identity = _fuzzy_query_identity(query)
        for suggestion in await self.suggest_search_titles(query, limit=3):
            if suggestion == query_identity:
                continue
            suggestion_words = suggestion.split()[:12]
            if not suggestion_words:
                continue
            candidates, next_cursor = await self._indexed_token_search(
                [suggestion_words], candidate_limit, None, failed=failed
            )
            ranked = rank_search_results(query, candidates, max_results)
            if ranked:
                return {"results": ranked, "next_cursor": next_cursor, "tokens": suggestion_words}
        return {"results": [], "next_cursor": None}

    async def get_search_page(self, query, max_results=40, cursor=None):
        """Return a short-lived cached keyset page."""
        if isinstance(query, list):
            normalized_query = tuple(str(item).strip().lower() for item in query)
        else:
            normalized_query = str(query).strip().lower()
        cache_key = stable_cache_key(normalized_query, int(max_results), cursor or {})
        cached = await local_state.get_json("search-query", cache_key)
        if cached is not None:
            return cached
        page = await self._get_search_page_uncached(query, max_results, cursor)
        if not page.get("incomplete"):  # the next search tries again
            await local_state.set_json("search-query", cache_key, page, ttl=120)
        return page

    async def get_search_results(self, query, max_results=40, offset=0):
        """Compatibility API implemented with keyset pages, never ``skip``."""
        remaining = max(0, int(offset))
        cursor = None
        while True:
            page_size = max(int(max_results), min(100, remaining + int(max_results)))
            page = await self.get_search_page(query, page_size, cursor)
            results = page["results"]
            if remaining < len(results):
                return results[remaining : remaining + int(max_results)]
            remaining -= len(results)
            cursor = page.get("next_cursor")
            if not cursor or not results:
                return []

    async def count_search_matches(self, words, cap=SEARCH_COUNT_CAP, failed=None):
        """Count indexed token matches on every readable shard in parallel.

        Each shard runs ``count_documents`` on the multikey ``search_tokens``
        filter with ``limit=cap + 1`` and a 2 s budget, so the work is bounded
        by the index range of the chosen token and never scans file names.
        Returns ``(total, capped)``; ``capped`` means more than ``cap`` exist.
        """
        words = list(dict.fromkeys(word for word in words or [] if word))
        if not words:
            return 0, False
        filter_mongo = {"search_tokens": {"$all": words}}

        async def _count(index):
            try:
                async with asyncio.timeout(2.5):
                    return await self.file_cols[index].count_documents(
                        filter_mongo, limit=cap + 1, maxTimeMS=2000
                    )
            except Exception as e:
                logger.warning(
                    "Search count Cluster %s skipped error_type=%s", index + 1, type(e).__name__
                )
                if failed is not None:
                    failed.append(index)
                return 0

        counts = await asyncio.gather(*[_count(index) for index in self.readable_shard_indices()])
        total = sum(int(count or 0) for count in counts)
        return (cap, True) if total > cap else (total, False)

    async def fetch_search_matches(self, words, limit=SEARCH_COUNT_CAP, failed=None):
        """Return up to ``limit`` slim token matches (no sort, index order)."""
        words = list(dict.fromkeys(word for word in words or [] if word))
        if not words:
            return []
        filter_mongo = {"search_tokens": {"$all": words}}
        projection = {"file_name": 1, "file_size": 1, "file_id": 1, "needs_rebind": 1}

        async def _fetch(index):
            try:
                async with asyncio.timeout(4.0):
                    cursor = (
                        self.file_cols[index].find(filter_mongo, projection).limit(limit).max_time_ms(3000)
                    )
                    return [doc async for doc in cursor if not doc.get("needs_rebind")]
            except Exception as e:
                logger.warning(
                    "Search fetch Cluster %s skipped error_type=%s", index + 1, type(e).__name__
                )
                if failed is not None:
                    failed.append(index)
                return []

        shards = await asyncio.gather(*[_fetch(index) for index in self.readable_shard_indices()])
        # Round-robin across shards before the cut so the first shard cannot
        # fill the whole limit on its own.
        interleaved = [doc for row in zip_longest(*shards) for doc in row if doc is not None]
        return deduplicate_search_results(interleaved)[:limit]

    async def get_full_search_results(self, query, cap=SEARCH_COUNT_CAP):
        """Every match for a user search, best (fuzzy-ranked) matches first.

        The normal ranked page decides which token set matched (exact,
        relaxed or typo-corrected). When the indexed count says there are
        more matches, up to ``cap`` of them are fetched and ranked together;
        matches below the fuzzy cutoff are returned separately as ``extra``.
        """
        page = await self.get_search_page(query, max_results=100)
        ranked = list(page.get("results") or [])
        tokens = page.get("tokens") or []
        if not ranked or not tokens:
            return {
                "ranked": ranked,
                "extra": [],
                "total": len(ranked),
                "capped": False,
                "incomplete": bool(page.get("incomplete")),
            }
        failed = []  # shards that did not answer: the list may be short
        total, capped = await self.count_search_matches(tokens, cap, failed)
        extra = []
        if total > len(ranked):
            matches = await self.fetch_search_matches(tokens, cap, failed)
            ranked_all = await asyncio.to_thread(rank_search_results, query, matches, cap)
            seen = {str(doc.get("_id")) for doc in ranked_all}
            ranked = ranked_all + [doc for doc in ranked if str(doc.get("_id")) not in seen]
            seen = {str(doc.get("_id")) for doc in ranked}
            extra = [
                doc
                for doc in matches
                if str(doc.get("_id")) not in seen
                and _words_in_order(tokens, doc.get("file_name", ""))
            ]
        return {
            "ranked": ranked,
            "extra": extra,
            "total": max(total, len(ranked)),
            "capped": capped,
            "incomplete": bool(page.get("incomplete") or failed or self.unavailable_shards()),
        }

    async def get_prefix_suggestions(self, query, limit=3):
        return await self.suggest_search_titles(query, limit=limit)

    async def save_search(self, session_id, data, ttl=600):
        await local_state.set_json("search-session", session_id, data, ttl=ttl)

    async def get_search(self, session_id):
        return await local_state.get_json("search-session", session_id)

    async def clear_old_searches(self, expiry_seconds=600):
        return 0
