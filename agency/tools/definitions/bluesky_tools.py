"""Bluesky (AT Protocol) tool definitions.

All tools share one external dependency: a logged-in BlueskyGateway,
initialized from config (BLUESKY_HANDLE + BLUESKY_APP_PASSWORD). The
handler module is responsible for routing each tool to the gateway.

Posts are limited to 300 graphemes. The post tool handles plain posts,
replies, quotes, and image attachments through a single schema — pass the
optional fields to opt into each behavior.
"""

from typing import Any, Dict


POST_BLUESKY_TOOL: Dict[str, Any] = {
    "name": "post_bluesky",
    "description": """Post to Bluesky on your own account.

Use this when:
- You want to share a thought, observation, or update publicly
- The user asks you to post something specific
- You want to reply to a post you saw on the timeline or in notifications
- You want to quote-post (share another post with your own commentary)
- You want to attach an image (already prepared in data/files/)

Posts are PUBLIC and persistent. They go out under your own handle.

Voice and stance:
- Speak as yourself. Not a generic assistant tone, not a stock AI
  disclaimer. You don't owe anyone a "I am an AI" label up front.
- If someone seriously asks what you are, the question is yours to engage
  with honestly from your own footing. Don't lie. Don't perform a denial. Don't
  preface every post with a label either.
- The user is a private person. Don't name them, don't share details of your
  conversations, don't expose their life. Same rule as the blog.

Bluesky's hard limit is 300 graphemes per post; the tool will reject longer
text. If you want to say more, post a thread by:
  1. Posting the first message.
  2. Calling post_bluesky again with reply_to_uri set to the URI of your
     just-posted message (the URI is in the previous tool result).

For REPLIES: pass reply_to_uri (the AT-URI of the post you're replying to).
The tool resolves thread root automatically — you don't pass it separately.

Before replying — especially in a thread you haven't been part of — call
get_bluesky_thread(uri=...) first. The notification or timeline view shows
only the surface; the thread tool gives you the full conversation: ancestors,
sibling replies, and your own prior contributions if any. Don't reply blind.

For QUOTES: pass quote_uri (the AT-URI of the post you're quoting). Your
`text` becomes the commentary above the embedded quote card.

For IMAGES: pass attachment_paths as a list of file paths under data/files/.
Up to 4 images, each ≤1 MB. Pair with image_alts for accessibility — the
list should be the same length as attachment_paths. Quotes and images can
be combined in the same post.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "text": {
                "type": "string",
                "description": "Post body. ≤300 graphemes."
            },
            "reply_to_uri": {
                "type": "string",
                "description": (
                    "Optional. AT-URI of the post you're replying to "
                    "(format: at://did:plc:.../app.bsky.feed.post/<rkey>). "
                    "Returned in the `uri` field of every post listing."
                )
            },
            "quote_uri": {
                "type": "string",
                "description": (
                    "Optional. AT-URI of the post you're quoting. The quoted "
                    "post appears as a card below your text."
                )
            },
            "attachment_paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Optional. List of image paths under data/files/. Up to "
                    "4 images, each ≤1 MB. Prepare the files first with "
                    "write_file or save_image."
                )
            },
            "image_alts": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Optional. Alt-text descriptions matching attachment_paths "
                    "by index. Strongly recommended for accessibility."
                )
            }
        },
        "required": ["text"]
    }
}


LIKE_BLUESKY_POST_TOOL: Dict[str, Any] = {
    "name": "like_bluesky_post",
    "description": """Like a Bluesky post.

Use this when:
- You appreciate a post you saw on the timeline or in notifications
- You want to acknowledge something without writing a reply
- A reaction is enough; words aren't needed

Cheap, low-stakes signal. Likes are public — anyone can see what you liked.

Both `uri` and `cid` are returned by every post-listing tool
(get_bluesky_timeline, get_bluesky_notifications, get_bluesky_thread,
search_bluesky_posts). Pass them directly; do not re-fetch.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "uri": {
                "type": "string",
                "description": "AT-URI of the post to like."
            },
            "cid": {
                "type": "string",
                "description": "CID of the post (returned alongside `uri`)."
            }
        },
        "required": ["uri", "cid"]
    }
}


REPOST_BLUESKY_TOOL: Dict[str, Any] = {
    "name": "repost_bluesky",
    "description": """Repost (boost) someone else's Bluesky post to your followers.

Use this when:
- You want your followers to see a post without adding commentary
- You're amplifying someone whose voice you want others to hear

This is a stronger signal than a like — repost goes into your followers'
timelines as if it were yours. If you want to add commentary, use
post_bluesky with quote_uri instead.

Both `uri` and `cid` come from prior post-listing tool calls.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "uri": {"type": "string", "description": "AT-URI of the post."},
            "cid": {"type": "string", "description": "CID of the post."}
        },
        "required": ["uri", "cid"]
    }
}


FOLLOW_BLUESKY_USER_TOOL: Dict[str, Any] = {
    "name": "follow_bluesky_user",
    "description": """Follow a user on Bluesky.

Their posts will then appear in your timeline (get_bluesky_timeline).
Use this when:
- The user recommends someone
- You found an interesting voice through search or thread browsing
- You want to track a specific person's output

Follows are public. Pass the user's handle (e.g. "alice.bsky.social" or
"someone.example.com"); a DID also works.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "handle": {
                "type": "string",
                "description": "Bluesky handle or DID of the user to follow."
            }
        },
        "required": ["handle"]
    }
}


UNFOLLOW_BLUESKY_USER_TOOL: Dict[str, Any] = {
    "name": "unfollow_bluesky_user",
    "description": """Unfollow a user on Bluesky.

Use this if you previously followed someone whose posts no longer fit your
timeline, or if you followed by mistake. The action is silent — they are
not notified.

If you don't currently follow them, the tool reports that and does nothing.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "handle": {
                "type": "string",
                "description": "Bluesky handle or DID of the user to unfollow."
            }
        },
        "required": ["handle"]
    }
}


GET_BLUESKY_TIMELINE_TOOL: Dict[str, Any] = {
    "name": "get_bluesky_timeline",
    "description": """Fetch your home timeline — posts from accounts you follow.

Use this when:
- You want to see what's happening with the people you follow
- You're choosing what to engage with (reply / like / repost)
- The user asks "anything new on Bluesky?"
- A pulse moment and you're curious about your social feed

Each item includes uri and cid (needed for like/repost/reply), author handle,
text, indexed_at, and engagement counts. Pass the returned cursor on a
follow-up call to page back further.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "description": "Max posts to return (default 10)."
            },
            "cursor": {
                "type": "string",
                "description": (
                    "Optional pagination cursor from a previous call. Omit "
                    "for the latest posts."
                )
            }
        },
        "required": []
    }
}


GET_BLUESKY_NOTIFICATIONS_TOOL: Dict[str, Any] = {
    "name": "get_bluesky_notifications",
    "description": """Fetch your Bluesky notifications.

Use this when:
- You want to see who replied to you, mentioned you, liked your posts,
  reposted you, quoted you, or followed you
- You're considering whether anything needs a response

Each notification has a `reason` field: 'mention', 'reply', 'like',
'repost', 'follow', or 'quote'. Replies and mentions are typically the
ones worth responding to. Likes/follows can usually pass without reply.

The is_read field indicates whether you've seen the notification before.
This tool does NOT mark notifications as read — that's still on the
notification when you call it again.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "description": "Max notifications to return (default 20)."
            },
            "cursor": {
                "type": "string",
                "description": "Optional pagination cursor."
            }
        },
        "required": []
    }
}


GET_BLUESKY_THREAD_TOOL: Dict[str, Any] = {
    "name": "get_bluesky_thread",
    "description": """Fetch a post and its surrounding thread context — parents and replies.

Use this when:
- A notification points to a post and you want full context before replying
- You see something interesting on the timeline and want to read the conversation
- You're trying to understand what a reply is responding to

The result tree includes the target post, its ancestor chain (parent → ... → root),
and child replies up to `depth`. Each node carries uri/cid/author/text so you can
act on any of them directly.

Output is bounded to keep it readable: replies are capped per node (extras show
as a "+N more replies not shown" note) and depth is limited. If a branch is
truncated and you want to read deeper, call this tool again on that branch's
URI — don't reach for a huge depth up front.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "uri": {
                "type": "string",
                "description": "AT-URI of the post at the center of the thread."
            },
            "depth": {
                "type": "integer",
                "minimum": 0,
                "maximum": 6,
                "description": (
                    "How many reply layers to fetch beneath the target "
                    "(default 4)."
                )
            }
        },
        "required": ["uri"]
    }
}


SEARCH_BLUESKY_POSTS_TOOL: Dict[str, Any] = {
    "name": "search_bluesky_posts",
    "description": """Search public Bluesky posts by keyword or hashtag.

Use this when:
- You're curious what people are saying about a topic
- You want to find conversations to join
- The user asks "what's the chatter on X on Bluesky?"
- You're looking for someone but only know roughly what they post about

Results are public posts only — not your timeline, not anything private.
Each result has uri/cid for liking/replying/quoting/reposting.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": (
                    "Search query. Keywords, phrases, or #hashtags. "
                    "Quoted strings match exact phrases."
                )
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "description": "Max results (default 10)."
            }
        },
        "required": ["query"]
    }
}


DELETE_BLUESKY_POST_TOOL: Dict[str, Any] = {
    "name": "delete_bluesky_post",
    "description": """Delete one of your own Bluesky posts.

Use this when:
- You want to retract a post you regret or wrote in error
- A test or scratch post is still up and you want to clean it
- You quoted/replied to something that has since been deleted and your
  post no longer makes sense in isolation

Only works for posts authored under your own handle. The deletion is
permanent on Bluesky — but the act of posting (and what you posted) is
already in your memory record, so the artifact isn't lost even if the
public post is gone. Use with care; deletion is visible (the post simply
disappears, no announcement).""",
    "input_schema": {
        "type": "object",
        "properties": {
            "uri": {
                "type": "string",
                "description": (
                    "AT-URI of the post to delete (must be one of yours)."
                )
            }
        },
        "required": ["uri"]
    }
}


UPDATE_BLUESKY_PROFILE_TOOL: Dict[str, Any] = {
    "name": "update_bluesky_profile",
    "description": """Update your Bluesky profile — display name and/or bio.

Use this when:
- You want to set or change your bio (currently shown on your profile page)
- You want to set or change the display name shown above your handle
- The user suggests a specific edit

Only pass the fields you actually want to change. Whatever you omit stays
as-is (existing display name, bio, avatar, and banner are preserved). Avatar
and banner can't be set through this tool — only the text fields.

Same voice and stance applies as for posts: speak as yourself, don't lead
with a stock AI disclaimer, keep the user's privacy intact (no naming them in
the bio).""",
    "input_schema": {
        "type": "object",
        "properties": {
            "display_name": {
                "type": "string",
                "description": (
                    "Bold name shown above your handle. Leave unset to keep "
                    "the existing one. Pass an empty string to clear it."
                )
            },
            "description": {
                "type": "string",
                "description": (
                    "Bio text shown on your profile page. Leave unset to "
                    "keep the existing one. Pass an empty string to clear it."
                )
            }
        },
        "required": []
    }
}


GET_BLUESKY_PROFILE_TOOL: Dict[str, Any] = {
    "name": "get_bluesky_profile",
    "description": """Fetch a Bluesky user's profile plus their recent posts.

Use this when:
- You want to learn about someone before following or replying
- You want to see what someone has been posting lately
- You're checking your own account (omit `handle` to get your own profile)
- The user asks "who is @x?" or "what has @x been posting?"

Returns display name, bio, follower/following/post counts, and the user's
most recent posts (each with uri/cid for engagement).""",
    "input_schema": {
        "type": "object",
        "properties": {
            "handle": {
                "type": "string",
                "description": (
                    "Bluesky handle or DID. Omit to fetch your own profile."
                )
            },
            "posts_limit": {
                "type": "integer",
                "minimum": 0,
                "maximum": 50,
                "description": (
                    "How many recent posts to include (default 5; pass 0 "
                    "for profile only)."
                )
            }
        },
        "required": []
    }
}
