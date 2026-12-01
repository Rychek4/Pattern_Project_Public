"""
Pattern Project - Browser Automation for Delegate Sub-Agents

Provides Playwright-based browser tools for the delegation system. The
delegate sub-agent uses these tools to interact with websites: navigate,
read pages, click elements, type text, and access credentials.

The delegate sees a page as Playwright's AI-mode ARIA snapshot and addresses
elements by the refs that snapshot carries — one primitive for both reading
and acting (see page_reader.py for why, and tools.py for the invariant that
keeps refs fresh).

Browser instances are lazy-initialized (only started on first tool use) and
run headless. Per-service session persistence (cookies/storage) allows logins
to survive across delegation tasks.
"""
