import sys


def read_with_pdfium(path):
    import pypdfium2

    pdf = pypdfium2.PdfDocument(path)
    parts = []
    for i in range(len(pdf)):
        page = pdf[i]
        text_page = page.get_textpage()
        parts.append(text_page.get_text_bounded())
        text_page.close()
        page.close()
    return "\n".join(parts)


def read_with_pypdf(path):
    from pypdf import PdfReader

    return "\n".join(page.extract_text() or "" for page in PdfReader(path).pages)


def main():
    path = sys.argv[1]
    try:
        text = read_with_pdfium(path)
    except Exception:
        text = read_with_pypdf(path)
    sys.stdout.buffer.write(text.encode("utf-8", "replace"))


if __name__ == "__main__":
    main()
