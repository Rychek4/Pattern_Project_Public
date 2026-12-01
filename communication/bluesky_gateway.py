"""
Pattern Project - Bluesky Gateway
AT Protocol integration for posting, reading the timeline, notifications,
and the rest of the Bluesky social surface.

Auth uses an app password (bsky.app → Settings → App Passwords), exchanged
on first login for a session token that is cached on disk and auto-refreshed
by the atproto SDK. The app password is only re-used if the cached session
is rejected (revoked, expired beyond refresh, etc.).
"""

import os
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Any, List

from core.logger import log_info, log_error, log_success, log_warning


@dataclass
class BlueskyResult:
    """
    Result from a Bluesky gateway operation.

    Mirrors GmailResult / CalendarResult so handler code stays uniform.
    """
    success: bool
    message: str
    data: Optional[Any] = None
    timestamp: Optional[datetime] = None

    def __post_init__(self):
        if self.timestamp is None:
            self.timestamp = datetime.now()

    def __str__(self) -> str:
        status = "Success" if self.success else "Failed"
        return f"{status}: {self.message}"


class BlueskyGateway:
    """
    Bluesky gateway using the atproto SDK.

    Lazy-initialized: the atproto Client is constructed on first use, so
    importing this module is cheap and doesn't require credentials.
    Session string is persisted to BLUESKY_SESSION_PATH and reused across
    process restarts so we don't burn the app password on every boot.
    """

    def __init__(
        self,
        handle: str,
        app_password: str,
        session_path: str,
    ):
        """
        Args:
            handle: Bluesky handle (e.g. "ai.example.com")
            app_password: App password from bsky.app Settings → App Passwords
                (format like "xxxx-xxxx-xxxx-xxxx"). NOT the main password.
            session_path: Filesystem path where the session string is cached.
        """
        self.handle = handle
        self.app_password = app_password
        self.session_path = session_path
        self._client = None

    def is_available(self) -> bool:
        """Both a handle and an app password must be configured."""
        return bool(self.handle and self.app_password)

    # =========================================================================
    # CLIENT / SESSION MANAGEMENT
    # =========================================================================

    def _get_client(self):
        """
        Get or create the authenticated atproto Client.

        Order of operations:
          1. Return cached client if already authed in this process.
          2. Try to restore a saved session string from disk.
          3. Fall back to a fresh login with handle + app password.

        Raises:
            RuntimeError: if credentials are missing or both restore and
                login attempts fail.
        """
        if self._client is not None:
            return self._client

        if not self.is_available():
            raise RuntimeError(
                "Bluesky credentials missing. Set BLUESKY_HANDLE and "
                "BLUESKY_APP_PASSWORD in .env."
            )

        try:
            from atproto import Client
        except ImportError as e:
            raise RuntimeError(
                "atproto package not installed. Run: pip install atproto"
            ) from e

        client = Client()

        session_string = self._load_session()
        if session_string:
            try:
                client.login(session_string=session_string)
                log_info(f"Bluesky session restored for @{self.handle}")
                self._client = client
                return self._client
            except Exception as e:
                log_warning(
                    f"Bluesky cached session rejected ({e}); "
                    "falling back to app-password login"
                )

        try:
            client.login(self.handle, self.app_password)
        except Exception as e:
            log_error(f"Bluesky login failed for @{self.handle}: {e}")
            raise

        try:
            self._save_session(client.export_session_string())
        except Exception as e:
            log_warning(f"Could not persist Bluesky session: {e}")

        log_success(f"Bluesky logged in as @{self.handle}")
        self._client = client
        return self._client

    def _load_session(self) -> Optional[str]:
        """Read the cached session string, or None if missing/empty."""
        if not self.session_path or not os.path.exists(self.session_path):
            return None
        try:
            with open(self.session_path, "r") as f:
                content = f.read().strip()
                return content or None
        except Exception as e:
            log_warning(f"Could not read Bluesky session file: {e}")
            return None

    def _save_session(self, session_string: str) -> None:
        """Persist the session string with restrictive permissions."""
        if not self.session_path:
            return
        parent = os.path.dirname(self.session_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(self.session_path, "w") as f:
            f.write(session_string)
        try:
            os.chmod(self.session_path, 0o600)
        except Exception:
            # chmod is best-effort (e.g. unsupported on Windows)
            pass

    # =========================================================================
    # READ METHODS
    # =========================================================================

    def get_profile(self, actor: Optional[str] = None) -> BlueskyResult:
        """
        Fetch a profile. Defaults to the AI's own.

        Args:
            actor: handle or DID. If None, uses the configured handle.
        """
        try:
            client = self._get_client()
            target = actor or self.handle
            profile = client.get_profile(target)
            return BlueskyResult(
                success=True,
                message=f"profile for @{target}",
                data={
                    "did": profile.did,
                    "handle": profile.handle,
                    "display_name": getattr(profile, "display_name", None),
                    "description": getattr(profile, "description", None),
                    "followers_count": getattr(profile, "followers_count", 0),
                    "follows_count": getattr(profile, "follows_count", 0),
                    "posts_count": getattr(profile, "posts_count", 0),
                    # following_uri is the AT-URI of OUR follow record for them
                    # (used for unfollow). None if we don't follow them.
                    "following_uri": (
                        getattr(getattr(profile, "viewer", None),
                                "following", None)
                    ),
                    # followed_by_uri is the AT-URI of THEIR follow record for
                    # us (set if they follow us).
                    "followed_by_uri": (
                        getattr(getattr(profile, "viewer", None),
                                "followed_by", None)
                    ),
                },
            )
        except Exception as e:
            return BlueskyResult(
                success=False,
                message=f"get_profile failed: {e}",
            )

    def get_timeline(
        self, limit: int = 10, cursor: Optional[str] = None
    ) -> BlueskyResult:
        """Fetch the authenticated user's home timeline."""
        try:
            client = self._get_client()
            kwargs = {"limit": limit}
            if cursor:
                kwargs["cursor"] = cursor
            feed = client.get_timeline(**kwargs)
            return BlueskyResult(
                success=True,
                message=f"{len(feed.feed)} posts",
                data={
                    "items": [self._post_to_dict(fv.post) for fv in feed.feed],
                    "cursor": feed.cursor,
                },
            )
        except Exception as e:
            return BlueskyResult(
                success=False, message=f"get_timeline failed: {e}"
            )

    def get_notifications(
        self, limit: int = 20, cursor: Optional[str] = None
    ) -> BlueskyResult:
        """
        Fetch notifications (mentions, replies, likes, reposts, follows, quotes).

        Each notification carries a `reason` field: 'mention', 'reply',
        'like', 'repost', 'follow', 'quote'.
        """
        try:
            client = self._get_client()
            params = {"limit": limit}
            if cursor:
                params["cursor"] = cursor
            resp = client.app.bsky.notification.list_notifications(params)
            items = []
            for n in resp.notifications:
                items.append({
                    "uri": n.uri,
                    "cid": n.cid,
                    "reason": n.reason,
                    "reason_subject": getattr(n, "reason_subject", None),
                    "is_read": getattr(n, "is_read", False),
                    "indexed_at": n.indexed_at,
                    "author_handle": n.author.handle,
                    "author_display_name": getattr(
                        n.author, "display_name", None
                    ),
                    "text": getattr(getattr(n, "record", None), "text", ""),
                })
            return BlueskyResult(
                success=True,
                message=f"{len(items)} notifications",
                data={"items": items, "cursor": resp.cursor},
            )
        except Exception as e:
            return BlueskyResult(
                success=False,
                message=f"get_notifications failed: {e}",
            )

    def get_thread(
        self, uri: str, depth: int = 4
    ) -> BlueskyResult:
        """Fetch a post and surrounding thread context.

        Deep, wide threads are the main driver of oversized tool results (and
        the token cost that follows them through the rest of an agentic loop),
        so `depth` is clamped to a hard ceiling and the rendered tree is bounded
        on both depth and reply-breadth by _thread_to_dict. If the AI wants more
        of a truncated branch, it calls get_thread again on that branch's URI.
        """
        try:
            client = self._get_client()
            depth = max(0, min(depth, 6))
            resp = client.get_post_thread(uri=uri, depth=depth)
            thread = self._thread_to_dict(resp.thread, max_depth=depth)
            return BlueskyResult(
                success=True,
                message=f"thread for {uri}",
                data={"thread": thread},
            )
        except Exception as e:
            return BlueskyResult(
                success=False, message=f"get_thread failed: {e}"
            )

    def search_posts(
        self, query: str, limit: int = 10
    ) -> BlueskyResult:
        """Search public posts by keyword/hashtag."""
        try:
            client = self._get_client()
            resp = client.app.bsky.feed.search_posts(
                {"q": query, "limit": limit}
            )
            return BlueskyResult(
                success=True,
                message=f"{len(resp.posts)} results for '{query}'",
                data={
                    "items": [self._post_to_dict(p) for p in resp.posts],
                    "cursor": getattr(resp, "cursor", None),
                },
            )
        except Exception as e:
            return BlueskyResult(
                success=False, message=f"search_posts failed: {e}"
            )

    def get_author_feed(
        self, actor: str, limit: int = 10, cursor: Optional[str] = None
    ) -> BlueskyResult:
        """Fetch a user's recent posts."""
        try:
            client = self._get_client()
            params = {"actor": actor, "limit": limit}
            if cursor:
                params["cursor"] = cursor
            resp = client.get_author_feed(**params)
            return BlueskyResult(
                success=True,
                message=f"{len(resp.feed)} posts by {actor}",
                data={
                    "items": [self._post_to_dict(fv.post) for fv in resp.feed],
                    "cursor": resp.cursor,
                },
            )
        except Exception as e:
            return BlueskyResult(
                success=False, message=f"get_author_feed failed: {e}"
            )

    # =========================================================================
    # WRITE METHODS
    # =========================================================================

    def post(
        self,
        text: str,
        reply_to_uri: Optional[str] = None,
        quote_uri: Optional[str] = None,
        image_paths: Optional[List[str]] = None,
        image_alts: Optional[List[str]] = None,
    ) -> BlueskyResult:
        """
        Create a post. Handles plain posts, replies, quotes, and image posts.

        Args:
            text: post body (≤300 graphemes — Bluesky's hard limit)
            reply_to_uri: if set, this becomes a reply to that post
            quote_uri: if set, the post embeds the quoted record
            image_paths: list of local image paths (≤4, each ≤1MB)
            image_alts: parallel list of alt text strings (recommended)

        Returns:
            BlueskyResult with data={"uri": ..., "cid": ...} on success.
        """
        try:
            client = self._get_client()
            from atproto import models

            if len(text) > 300:
                return BlueskyResult(
                    success=False,
                    message=(
                        f"post text is {len(text)} chars; Bluesky limit is "
                        "300 graphemes. Shorten and retry."
                    ),
                )

            # --- Resolve reply ref ---
            reply_ref = None
            if reply_to_uri:
                reply_ref = self._build_reply_ref(reply_to_uri)

            # --- Build embed (quote, images, or quote-with-images) ---
            embed = self._build_embed(
                quote_uri=quote_uri,
                image_paths=image_paths or [],
                image_alts=image_alts or [],
            )

            kwargs = {"text": text}
            if reply_ref is not None:
                kwargs["reply_to"] = reply_ref
            if embed is not None:
                kwargs["embed"] = embed

            resp = client.send_post(**kwargs)
            return BlueskyResult(
                success=True,
                message=f"posted ({len(text)} chars)",
                data={"uri": resp.uri, "cid": resp.cid, "text": text},
            )
        except Exception as e:
            return BlueskyResult(success=False, message=f"post failed: {e}")

    def like(self, uri: str, cid: str) -> BlueskyResult:
        """Like a post."""
        try:
            client = self._get_client()
            resp = client.like(uri=uri, cid=cid)
            return BlueskyResult(
                success=True,
                message=f"liked {uri}",
                data={"like_uri": resp.uri},
            )
        except Exception as e:
            return BlueskyResult(success=False, message=f"like failed: {e}")

    def repost(self, uri: str, cid: str) -> BlueskyResult:
        """Repost (boost) a post."""
        try:
            client = self._get_client()
            resp = client.repost(uri=uri, cid=cid)
            return BlueskyResult(
                success=True,
                message=f"reposted {uri}",
                data={"repost_uri": resp.uri},
            )
        except Exception as e:
            return BlueskyResult(success=False, message=f"repost failed: {e}")

    def follow(self, actor: str) -> BlueskyResult:
        """Follow a user by handle or DID."""
        try:
            client = self._get_client()
            did = self._resolve_did(actor)
            resp = client.follow(did)
            return BlueskyResult(
                success=True,
                message=f"followed {actor}",
                data={"follow_uri": resp.uri, "did": did},
            )
        except Exception as e:
            return BlueskyResult(success=False, message=f"follow failed: {e}")

    def unfollow(self, actor: str) -> BlueskyResult:
        """
        Unfollow a user. Looks up the follow record URI from the profile's
        viewer state, then deletes that record.
        """
        try:
            client = self._get_client()
            profile = client.get_profile(actor)
            following_uri = getattr(
                getattr(profile, "viewer", None), "following", None
            )
            if not following_uri:
                return BlueskyResult(
                    success=False,
                    message=f"not currently following {actor}",
                )
            client.unfollow(following_uri)
            return BlueskyResult(
                success=True, message=f"unfollowed {actor}"
            )
        except Exception as e:
            return BlueskyResult(
                success=False, message=f"unfollow failed: {e}"
            )

    def delete_post(self, uri: str) -> BlueskyResult:
        """Delete one of our own posts by AT-URI."""
        try:
            client = self._get_client()
            client.delete_post(uri)
            return BlueskyResult(success=True, message=f"deleted {uri}")
        except Exception as e:
            return BlueskyResult(
                success=False, message=f"delete_post failed: {e}"
            )

    def update_profile(
        self,
        display_name: Optional[str] = None,
        description: Optional[str] = None,
    ) -> BlueskyResult:
        """
        Update the AI's Bluesky profile.

        Only the fields you pass change; anything left as None is preserved
        from the existing record (including avatar and banner, if set).

        Args:
            display_name: shown as the bold name above the handle.
            description: bio text shown on the profile page.
        """
        try:
            client = self._get_client()
            from atproto import models

            did = self._resolve_did(self.handle)

            existing_record = None
            existing_cid = None
            try:
                resp = client.com.atproto.repo.get_record(
                    {
                        "repo": did,
                        "collection": "app.bsky.actor.profile",
                        "rkey": "self",
                    }
                )
                existing_record = resp.value
                existing_cid = resp.cid
            except Exception:
                # New accounts may not have a profile record yet.
                pass

            def _existing(field):
                return getattr(existing_record, field, None) if existing_record else None

            new_display = display_name if display_name is not None else _existing("display_name")
            new_description = description if description is not None else _existing("description")

            new_record = models.AppBskyActorProfile.Record(
                display_name=new_display,
                description=new_description,
                avatar=_existing("avatar"),
                banner=_existing("banner"),
            )

            put_args = {
                "repo": did,
                "collection": "app.bsky.actor.profile",
                "rkey": "self",
                "record": new_record,
            }
            if existing_cid:
                put_args["swap_record"] = existing_cid

            client.com.atproto.repo.put_record(put_args)

            return BlueskyResult(
                success=True,
                message="profile updated",
                data={
                    "display_name": new_display,
                    "description": new_description,
                },
            )
        except Exception as e:
            return BlueskyResult(
                success=False, message=f"update_profile failed: {e}"
            )

    # =========================================================================
    # INTERNAL HELPERS
    # =========================================================================

    def _resolve_did(self, actor: str) -> str:
        """Return a DID. Pass-through if `actor` is already a DID."""
        if actor.startswith("did:"):
            return actor
        client = self._get_client()
        resp = client.resolve_handle(actor)
        return resp.did

    def _get_post_ref(self, uri: str):
        """
        Fetch a post by URI and return a strong-ref-friendly tuple of
        (uri, cid, record). Raises on lookup failure.
        """
        client = self._get_client()
        resp = client.get_posts([uri])
        if not resp.posts:
            raise RuntimeError(f"post not found: {uri}")
        p = resp.posts[0]
        return p.uri, p.cid, p.record

    def _build_reply_ref(self, parent_uri: str):
        """
        Build the ReplyRef for replying to `parent_uri`. Handles thread
        root resolution: if the parent is itself a reply, the thread root
        is parent.record.reply.root; otherwise root == parent.
        """
        from atproto import models

        parent_uri_, parent_cid, parent_record = self._get_post_ref(parent_uri)
        parent_ref = models.ComAtprotoRepoStrongRef.Main(
            uri=parent_uri_, cid=parent_cid
        )

        # Determine thread root
        parent_reply = getattr(parent_record, "reply", None)
        if parent_reply is not None and getattr(parent_reply, "root", None):
            root_ref = models.ComAtprotoRepoStrongRef.Main(
                uri=parent_reply.root.uri, cid=parent_reply.root.cid
            )
        else:
            root_ref = parent_ref

        return models.AppBskyFeedPost.ReplyRef(parent=parent_ref, root=root_ref)

    def _build_embed(
        self,
        quote_uri: Optional[str],
        image_paths: List[str],
        image_alts: List[str],
    ):
        """
        Build an embed for send_post. Combinations:
          - quote only            → AppBskyEmbedRecord.Main
          - images only           → AppBskyEmbedImages.Main
          - quote + images        → AppBskyEmbedRecordWithMedia.Main
          - neither               → None
        """
        from atproto import models

        # --- Images ---
        image_embed = None
        if image_paths:
            if len(image_paths) > 4:
                raise RuntimeError(
                    f"too many images ({len(image_paths)}); Bluesky allows ≤4"
                )
            images = []
            for i, path in enumerate(image_paths):
                blob = self._upload_image(path)
                alt = image_alts[i] if i < len(image_alts) else ""
                images.append(
                    models.AppBskyEmbedImages.Image(alt=alt, image=blob)
                )
            image_embed = models.AppBskyEmbedImages.Main(images=images)

        # --- Quote ---
        quote_embed = None
        if quote_uri:
            quoted_uri, quoted_cid, _ = self._get_post_ref(quote_uri)
            strong_ref = models.ComAtprotoRepoStrongRef.Main(
                uri=quoted_uri, cid=quoted_cid
            )
            quote_embed = models.AppBskyEmbedRecord.Main(record=strong_ref)

        if quote_embed and image_embed:
            return models.AppBskyEmbedRecordWithMedia.Main(
                record=quote_embed, media=image_embed
            )
        return quote_embed or image_embed

    def _upload_image(self, path: str):
        """
        Upload an image file and return the blob ref for use in an embed.

        Args:
            path: local filesystem path to the image (≤1MB).
        """
        if not os.path.exists(path):
            raise RuntimeError(f"image not found: {path}")
        size = os.path.getsize(path)
        # Bluesky's hard limit is 1,000,000 bytes per blob.
        if size > 1_000_000:
            raise RuntimeError(
                f"image too large ({size} bytes); Bluesky limit is 1,000,000."
            )
        client = self._get_client()
        with open(path, "rb") as f:
            data = f.read()
        resp = client.upload_blob(data)
        return resp.blob

    @staticmethod
    def _post_to_dict(post) -> dict:
        """Flatten a PostView into a JSON-friendly dict.

        Includes inline metadata the AI needs to reply with full context:
        whether the post is itself a reply, what it quotes, and what
        images are attached.
        """
        record = getattr(post, "record", None)
        out = {
            "uri": post.uri,
            "cid": post.cid,
            "author_handle": post.author.handle,
            "author_display_name": getattr(
                post.author, "display_name", None
            ),
            "text": getattr(record, "text", ""),
            "indexed_at": post.indexed_at,
            "like_count": getattr(post, "like_count", 0),
            "reply_count": getattr(post, "reply_count", 0),
            "repost_count": getattr(post, "repost_count", 0),
            "quote_count": getattr(post, "quote_count", 0),
        }

        # Reply context: is this post itself a reply to something?
        reply_ref = getattr(record, "reply", None) if record else None
        out["is_reply"] = reply_ref is not None
        if reply_ref is not None:
            parent_ref = getattr(reply_ref, "parent", None)
            if parent_ref is not None:
                out["reply_parent_uri"] = getattr(parent_ref, "uri", None)

        # Embed: quote-post and/or images, surfaced as flat fields
        embed = getattr(post, "embed", None)
        quote = BlueskyGateway._extract_quote(embed)
        if quote:
            out["quote_of"] = quote
        images = BlueskyGateway._extract_images(embed)
        if images:
            out["image_count"] = images["count"]
            out["image_alts"] = images["alts"]

        return out

    @staticmethod
    def _extract_quote(embed) -> Optional[dict]:
        """Pull {author, text, uri} from a quote-embed view, or return None.

        Handles both the bare quote embed and the record-with-media variant.
        Falls back gracefully if the SDK shape differs.
        """
        if embed is None:
            return None
        record = getattr(embed, "record", None)
        if record is None:
            return None
        author = getattr(record, "author", None)
        uri = getattr(record, "uri", None)
        if author is None or uri is None:
            return None
        value = getattr(record, "value", None)
        text = getattr(value, "text", "") if value is not None else ""
        return {
            "author": getattr(author, "handle", "?"),
            "text": text or "",
            "uri": uri,
        }

    @staticmethod
    def _extract_images(embed) -> Optional[dict]:
        """Pull {count, alts} from an images-embed view, or return None.

        Handles both the bare images embed and the record-with-media variant.
        """
        if embed is None:
            return None
        images = getattr(embed, "images", None)
        if images is None:
            media = getattr(embed, "media", None)
            if media is not None:
                images = getattr(media, "images", None)
        if not images:
            return None
        alts = [getattr(img, "alt", "") or "" for img in images]
        return {"count": len(images), "alts": alts}

    @classmethod
    def _thread_to_dict(
        cls,
        node,
        max_depth: int = 4,
        depth: int = 0,
        max_replies: int = 4,
    ) -> dict:
        """
        Recursively flatten a ThreadViewPost into a dict.

        Bounded on two axes so a single call can't dump an unbounded subtree
        into context (the dominant token cost of thread browsing):
          - `max_depth` caps how many levels deep we descend.
          - `max_replies` caps how many sibling replies we render per node; any
            beyond that are reported as a `more_replies` count so the AI knows
            there's more and can drill into that branch with another get_thread.
        """
        if depth >= max_depth:
            return {"truncated": True}
        # Posts that have been deleted or are unavailable arrive as
        # NotFoundPost / BlockedPost variants; surface them flat.
        if not hasattr(node, "post"):
            return {"unavailable": True, "type": type(node).__name__}

        result = cls._post_to_dict(node.post)
        parent = getattr(node, "parent", None)
        replies = getattr(node, "replies", None) or []
        if parent is not None:
            result["parent"] = cls._thread_to_dict(
                parent, max_depth, depth + 1, max_replies
            )
        if replies:
            shown = replies[:max_replies]
            result["replies"] = [
                cls._thread_to_dict(r, max_depth, depth + 1, max_replies)
                for r in shown
            ]
            if len(replies) > max_replies:
                result["more_replies"] = len(replies) - max_replies
        return result


# =============================================================================
# GLOBAL INSTANCE (matches gmail/calendar pattern)
# =============================================================================

_gateway: Optional[BlueskyGateway] = None


def get_bluesky_gateway() -> BlueskyGateway:
    """Return the global Bluesky gateway, initializing on demand."""
    global _gateway
    if _gateway is None:
        init_bluesky_gateway()
    return _gateway


def init_bluesky_gateway(
    handle: Optional[str] = None,
    app_password: Optional[str] = None,
    session_path: Optional[str] = None,
) -> BlueskyGateway:
    """
    Initialize the global Bluesky gateway from config (or explicit args).

    Safe to call multiple times — replaces the singleton.
    """
    global _gateway

    from config import (
        BLUESKY_HANDLE,
        BLUESKY_APP_PASSWORD,
        BLUESKY_SESSION_PATH,
    )

    _gateway = BlueskyGateway(
        handle=handle if handle is not None else BLUESKY_HANDLE,
        app_password=(
            app_password if app_password is not None else BLUESKY_APP_PASSWORD
        ),
        session_path=(
            session_path if session_path is not None else BLUESKY_SESSION_PATH
        ),
    )

    if _gateway.is_available():
        log_info(f"Bluesky gateway initialized (handle: @{_gateway.handle})")
    else:
        log_warning(
            "Bluesky gateway initialized but credentials are missing "
            "(BLUESKY_HANDLE / BLUESKY_APP_PASSWORD not set)"
        )

    return _gateway
