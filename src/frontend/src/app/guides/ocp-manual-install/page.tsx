"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import styles from "./guide.module.css";

/**
 * The MOP ships with the frontend as a static asset
 * (`public/guides/ocp-manual-install.md`) so the in-app copy, the repo copy and
 * an offline copy are all the same bytes. It is rendered client-side because
 * the guide is ~1,100 lines and does not belong in the JS bundle.
 */
const GUIDE_URL = "/guides/ocp-manual-install.md";

// Same allow-list/skipHtml posture as AssistantMessage: the markdown is
// first-party, but rendering still refuses raw HTML and unknown elements.
const allowedElements = [
  "p", "br", "strong", "em", "del", "h1", "h2", "h3", "h4", "h5", "h6",
  "ul", "ol", "li", "blockquote", "hr", "pre", "code",
  "table", "thead", "tbody", "tr", "th", "td", "a",
];

function GuideMarkdown({ markdown }: Readonly<{ markdown: string }>) {
  return (
    <div className={styles.doc}>
      <Markdown
        remarkPlugins={[remarkGfm]}
        skipHtml
        allowedElements={allowedElements}
        components={{
          a: ({ children, href }) => (
            <a href={href} target="_blank" rel="noopener noreferrer">
              {children}
            </a>
          ),
          table: ({ children }) => (
            <div
              className={styles.tableScroll}
              role="region"
              aria-label="Guide table"
              tabIndex={0}
            >
              <table>{children}</table>
            </div>
          ),
        }}
      >
        {markdown}
      </Markdown>
    </div>
  );
}

export default function OcpmManualInstallGuidePage() {
  const [markdown, setMarkdown] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    fetch(GUIDE_URL, { signal: controller.signal })
      .then((r) => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        return r.text();
      })
      .then(setMarkdown)
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        setError(
          err instanceof Error
            ? `Could not load the guide (${err.message}).`
            : "Could not load the guide.",
        );
      });
    return () => controller.abort();
  }, []);

  return (
    <div className={styles.page}>
      <Link href="/getting-started" className={styles.crumb}>
        ← Getting Started
      </Link>
      <h1 className={styles.title}>Deploy OCP by Hand (Manual Mode)</h1>
      <p className={styles.subtitle}>
        Method of procedure for installing OpenShift Container Platform inside a
        Troshka project with the Agent-Based Installer, for projects created with{" "}
        <code>install_via: manual</code>.
      </p>
      <div className={styles.toolbar}>
        <a href={GUIDE_URL} download>
          Download the Markdown
        </a>
        <a href={GUIDE_URL} target="_blank" rel="noopener noreferrer">
          Open raw
        </a>
        <span>Applies to Troshka v2026.12.09-011354 and later</span>
      </div>
      {error && (
        <p className={styles.error} role="alert">
          {error} You can still open the raw file from the link above.
        </p>
      )}
      {!markdown && !error && <p className={styles.status}>Loading guide…</p>}
      {markdown && <GuideMarkdown markdown={markdown} />}
    </div>
  );
}
