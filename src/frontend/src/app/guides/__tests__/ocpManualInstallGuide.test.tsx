import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";

vi.mock("next/link", () => ({
  default: ({
    href,
    children,
    ...rest
  }: { href: string; children: ReactNode } & Record<string, unknown>) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));

import OcpmManualInstallGuidePage from "@/app/guides/ocp-manual-install/page";

function mockFetch(body: string, ok = true) {
  global.fetch = vi.fn(() =>
    Promise.resolve({ ok, status: ok ? 200 : 500, text: () => Promise.resolve(body) }),
  ) as unknown as typeof fetch;
}

describe("ocp manual install guide page", () => {
  const realFetch = global.fetch;

  beforeEach(() => {
    mockFetch("# Guide Heading\n\nSome **body** text.\n");
  });

  afterEach(() => {
    global.fetch = realFetch;
    vi.restoreAllMocks();
  });

  it("fetches the published MOP and renders it", async () => {
    render(<OcpmManualInstallGuidePage />);

    expect(await screen.findByText("Guide Heading")).toBeInTheDocument();
    expect(screen.getByText("body")).toBeInTheDocument();
    expect(global.fetch).toHaveBeenCalledWith(
      "/guides/ocp-manual-install.md",
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
  });

  it("offers a download link to the raw markdown", async () => {
    render(<OcpmManualInstallGuidePage />);

    const links = await screen.findAllByRole("link", { name: /Download the Markdown|Open raw/i });
    expect(links.length).toBe(2);
    for (const link of links) {
      expect(link).toHaveAttribute("href", "/guides/ocp-manual-install.md");
    }
  });

  it("reports a load failure without hiding the raw link", async () => {
    mockFetch("", false);
    render(<OcpmManualInstallGuidePage />);

    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the guide");
    expect(screen.getByRole("link", { name: "Open raw" })).toBeInTheDocument();
  });
});
