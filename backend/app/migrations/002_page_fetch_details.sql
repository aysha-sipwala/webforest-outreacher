-- Why a page has no content, and where TinyFish's cleaned copy is (ticket B1).
ALTER TABLE pages ADD COLUMN fetch_error TEXT;
ALTER TABLE pages ADD COLUMN rendered_html_path TEXT;
