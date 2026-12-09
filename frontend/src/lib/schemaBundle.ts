import { errorFromResponse } from "../api/client";
import { withSchemaRetry } from "./schemaSession";
import type { HandoffSchema } from "./xmlViewerHandoff";

export function exportBundleUrl(schemaId: string): string {
  return `/api/schema/${schemaId}/export/bundle`;
}

/** Decode a percent-encoded header value; a malformed one is taken as it is. */
function decodeHeader(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

/** The file name of a Content-Disposition header; ``filename*`` (RFC 6266) wins, as it carries non-ASCII names. */
function filenameFromDisposition(header: string | null): string | null {
  const extended = header?.match(/filename\*=UTF-8''([^;]+)/i);
  if (extended) return decodeHeader(extended[1].trim());
  const match = header?.match(/filename="([^"]+)"/);
  return match ? match[1] : null;
}

/** The loaded schema as one downloadable file (single .xsd or ZIP of all files). */
export async function fetchSchemaBundle(): Promise<HandoffSchema> {
  return withSchemaRetry(async (schemaId) => {
    const response = await fetch(exportBundleUrl(schemaId));
    if (!response.ok) {
      throw await errorFromResponse(response);
    }
    const content = await response.arrayBuffer();
    const name = filenameFromDisposition(response.headers.get("content-disposition")) ?? "schema.xsd";
    const mainHeader = response.headers.get("x-main-filename");
    const mainFilename = mainHeader ? decodeHeader(mainHeader) : undefined;
    return name.endsWith(".zip") ? { name, content, mainFilename } : { name, content };
  });
}
