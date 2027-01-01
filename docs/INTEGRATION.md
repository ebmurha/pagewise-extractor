# Application integration

Use the document API for in-memory extraction.

```python
from pagewise_extract import ExtractOptions, extract

result = extract("input.pdf", options=ExtractOptions(pagewise=True))
data = result.to_dict()
for page in data["page_refs"]:
    print(page["page_number"], page["status"])
```

Check result and page statuses before consuming text. Use the source SHA-256 and physical page reference to join output back to the original document. Unresolved pages have empty spans. Add OCR or a compatible provider explicitly. [Result and provider contracts](API.md)

For durable PDF processing use `process_pdf(source, output_root, config=...)`. That API verifies the input and configuration against its checkpoint and retries failed or unattempted physical pages when compatible. Use an explicit run directory for changed settings. Keep the progress file and page artifacts together.

For applications retaining the published `pagewise-pdf-extractor` import and workflow, use the [v0.3.0 integration guide](https://github.com/ebmurha/pagewise-extractor/blob/v0.3.0/docs/INTEGRATION.md).
