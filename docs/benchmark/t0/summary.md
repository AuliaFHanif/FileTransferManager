# T0 benchmark summary (auto-generated)

| model | px | status | load s | VRAM peak MiB | VRAM delta MiB | valid JSON % | ok/n | http err | parse err | median s/img | p90 s/img | mean s/img |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| gemma3-4b | 640 | completed | 2.55 | 5958.0 | 4161.0 | 100.0 | 60/60 | 0 | 0 | 2.2 | 2.33 | 2.2 |
| qwen25vl-3b | 640 | completed | 2.05 | 5539.0 | 3723.0 | 98.3 | 59/60 | 0 | 1 | 0.9 | 1.01 | 0.94 |
| qwen3vl-4b | 512 | completed | 2.59 | 6120.0 | 4313.0 | 100.0 | 60/60 | 0 | 0 | 1.01 | 1.08 | 1.02 |
| qwen3vl-4b | 640 | completed | 2.55 | 6150.0 | 4339.0 | 100.0 | 60/60 | 0 | 0 | 1.05 | 1.15 | 1.06 |
| qwen3vl-4b | 768 | completed | 2.57 | 6181.0 | 4375.0 | 100.0 | 60/60 | 0 | 0 | 1.11 | 1.22 | 1.12 |

## Heuristic hit rates (hint only; visual review is the acceptance)

| model | px | screenshots | screenshots_text | memes_social | documents_papers | documents|receipts |
|---|---|---|---|---|---|---|
| gemma3-4b | 640 | 6/10 (60.0%) | 3/4 (75.0%) | 1/10 (10.0%) | 8/8 (100.0%) | 8/8 (100.0%) |
| qwen25vl-3b | 640 | 7/10 (70.0%) | 3/4 (75.0%) | 3/10 (30.0%) | 7/8 (87.5%) | 7/8 (87.5%) |
| qwen3vl-4b | 512 | 10/10 (100.0%) | 4/4 (100.0%) | 1/10 (10.0%) | 8/8 (100.0%) | 8/8 (100.0%) |
| qwen3vl-4b | 640 | 10/10 (100.0%) | 4/4 (100.0%) | 1/10 (10.0%) | 8/8 (100.0%) | 8/8 (100.0%) |
| qwen3vl-4b | 768 | 10/10 (100.0%) | 4/4 (100.0%) | 1/10 (10.0%) | 8/8 (100.0%) | 8/8 (100.0%) |

## Category distributions

### gemma3-4b @ 640px

| category | n |
|---|---|
| screenshots | 17 |
| documents | 14 |
| people | 12 |
| memes | 4 |
| nature | 3 |
| other | 3 |
| travel | 2 |
| pets | 1 |
| receipts | 1 |
| vehicles | 1 |
| events | 1 |
| food | 1 |

Per label group: documents_papers: {'documents': 4}; heic: {'people': 1, 'travel': 1}; camera_photo: {'screenshots': 4, 'pets': 1, 'nature': 1, 'documents': 1, 'travel': 1}; screenshots: {'screenshots': 3, 'memes': 1, 'documents': 1, 'receipts': 1}; android_media: {'people': 3, 'documents': 1, 'vehicles': 1, 'screenshots': 1}; pictures_download: {'memes': 2, 'other': 1, 'people': 1}; twitter: {'memes': 1, 'other': 1}; line: {'events': 1, 'screenshots': 1}; sdcard: {'people': 2, 'screenshots': 1, 'other': 1}; memes_social: {'people': 2, 'screenshots': 1, 'food': 1}; people_food_travel: {'documents': 1, 'screenshots': 1, 'people': 1, 'nature': 1}; screenshots_text: {'screenshots': 3, 'documents': 1}; instagram: {'people': 1, 'documents': 1}; telegram: {'screenshots': 2}; sdcard_camera: {'nature': 1, 'people': 1}; photoscans: {'documents': 2}; photoscans_ja: {'documents': 2}

- noted `00_KTP Farhan 1.jpg` (ID card (KTP), Indonesian): category=documents contains_text=True text_kind=document tags=['indonesian id', 'ktp card', 'personal information', 'name details', 'identification card'] caption='A close-up image of an Indonesian national identification card (KTP) displaying personal details.' valid=True
- noted `01_もし1000万円当ったら.jpg` (Japanese document photo): category=documents contains_text=True text_kind=handwriting tags=['japanese text', 'handwriting', 'document', 'letter'] caption='A handwritten Japanese document with text and a table.' valid=True
- noted `02_1623164944584-00c00333-7500-4adb-abd2-c92ffd77020a_.jpg` (PhotoScan scan/photo of paper): category=documents contains_text=True text_kind=handwriting tags=['indonesian text', 'literary analysis', 'narrative literature', 'apocalyptic fiction', 'text document', 'handwritten notes'] caption='A scanned page of Indonesian text discussing apocalyptic literature and its characteristics.' valid=True
- noted `03_1646061944883-2fe3f742-bc85-4df1-a12a-fb2daebc3236.jpg` (PhotoScan scan/photo of paper): category=documents contains_text=True text_kind=handwriting tags=['handwriting', 'japanese script', 'graph paper', 'exercise sheet'] caption='A page of handwritten Japanese text on graph paper, likely an exercise or practice sheet.' valid=True
- noted `04_IMG_7766.HEIC` (HEIC): category=people contains_text=True text_kind=none tags=['group photo', 'beach outing', 'outdoor gathering'] caption='A group of people poses for a photo on a sandy beach under a tree.' valid=True
- noted `05_IMG_7768.HEIC` (HEIC): category=travel contains_text=True text_kind=handwriting tags=['beach', 'group photo', 'outdoor', 'vacation'] caption='A large group of people poses for a photo on a sandy beach under a tree.' valid=True

### qwen25vl-3b @ 640px

| category | n |
|---|---|
| screenshots | 18 |
| documents | 14 |
| people | 9 |
| memes | 9 |
| nature | 3 |
| events | 2 |
| pets | 1 |
| receipts | 1 |
| vehicles | 1 |
| food | 1 |

Per label group: documents_papers: {'documents': 4}; heic: {'events': 1, 'people': 1}; camera_photo: {'screenshots': 3, 'documents': 2, 'pets': 1, 'nature': 1, 'people': 1}; screenshots: {'screenshots': 4, 'documents': 1, 'receipts': 1}; android_media: {'people': 2, 'documents': 1, 'vehicles': 1, 'memes': 1, 'screenshots': 1}; pictures_download: {'memes': 3, 'screenshots': 1}; twitter: {'memes': 2}; line: {'events': 1, 'screenshots': 1}; sdcard: {'memes': 2, 'screenshots': 1, 'people': 1}; memes_social: {'people': 2, 'screenshots': 1, 'food': 1}; people_food_travel: {'documents': 1, 'screenshots': 1, 'people': 1, 'nature': 1}; screenshots_text: {'screenshots': 3, 'documents': 1}; instagram: {'memes': 1, 'documents': 1}; telegram: {'screenshots': 2}; sdcard_camera: {'nature': 1, 'people': 1}; photoscans: {'documents': 2}; photoscans_ja: {'documents': 1, '(invalid)': 1}

- noted `00_KTP Farhan 1.jpg` (ID card (KTP), Indonesian): category=documents contains_text=True text_kind=id tags=['id card', 'personal information', 'id number', 'name', 'date of birth'] caption='Personal ID card with detailed personal and contact information.' valid=True
- noted `01_もし1000万円当ったら.jpg` (Japanese document photo): category=documents contains_text=True text_kind=handwriting tags=['handwriting', 'personal note', 'travel plans'] caption='Personal handwritten note detailing travel plans and financial details.' valid=True
- noted `02_1623164944584-00c00333-7500-4adb-abd2-c92ffd77020a_.jpg` (PhotoScan scan/photo of paper): category=documents contains_text=True text_kind=handwriting tags=['handwriting', 'feminism', 'feminist', 'feminine', 'gender'] caption='Handwritten text on a page, possibly a document or essay.' valid=True
- noted `03_1646061944883-2fe3f742-bc85-4df1-a12a-fb2daebc3236.jpg` (PhotoScan scan/photo of paper): category=documents contains_text=True text_kind=handwriting tags=['handwritten', 'text', 'writing'] caption='Handwritten text on lined paper' valid=True
- noted `04_IMG_7766.HEIC` (HEIC): category=events contains_text=True text_kind=screenshot tags=['beach', 'group', 'summer'] caption='Group photo of friends on a beach' valid=True
- noted `05_IMG_7768.HEIC` (HEIC): category=people contains_text=False text_kind=none tags=['beach', 'group', 'sitting', 'trees', 'sun'] caption='Group photo of people sitting on the beach with trees in the background.' valid=True

### qwen3vl-4b @ 512px

| category | n |
|---|---|
| screenshots | 20 |
| people | 17 |
| documents | 12 |
| nature | 3 |
| family | 2 |
| pets | 1 |
| travel | 1 |
| vehicles | 1 |
| memes | 1 |
| events | 1 |
| food | 1 |

Per label group: documents_papers: {'documents': 4}; heic: {'people': 2}; camera_photo: {'screenshots': 4, 'pets': 1, 'nature': 1, 'documents': 1, 'travel': 1}; screenshots: {'screenshots': 6}; android_media: {'people': 3, 'documents': 1, 'vehicles': 1, 'screenshots': 1}; pictures_download: {'people': 4}; twitter: {'memes': 1, 'people': 1}; line: {'events': 1, 'screenshots': 1}; sdcard: {'people': 4}; memes_social: {'screenshots': 1, 'people': 1, 'food': 1, 'family': 1}; people_food_travel: {'documents': 1, 'screenshots': 1, 'people': 1, 'nature': 1}; screenshots_text: {'screenshots': 4}; instagram: {'people': 1, 'documents': 1}; telegram: {'screenshots': 2}; sdcard_camera: {'nature': 1, 'family': 1}; photoscans: {'documents': 2}; photoscans_ja: {'documents': 2}

- noted `00_KTP Farhan 1.jpg` (ID card (KTP), Indonesian): category=documents contains_text=True text_kind=id tags=['id', 'photo', 'indonesia'] caption='Indonesian ID card with photo and personal details.' valid=True
- noted `01_もし1000万円当ったら.jpg` (Japanese document photo): category=documents contains_text=True text_kind=handwriting tags=['handwriting', 'japanese', 'note'] caption='Japanese handwritten note on lined paper' valid=True
- noted `02_1623164944584-00c00333-7500-4adb-abd2-c92ffd77020a_.jpg` (PhotoScan scan/photo of paper): category=documents contains_text=True text_kind=handwriting tags=['handwriting', 'notes', 'journal'] caption='Handwritten notes on a document page with text in Indonesian.' valid=True
- noted `03_1646061944883-2fe3f742-bc85-4df1-a12a-fb2daebc3236.jpg` (PhotoScan scan/photo of paper): category=documents contains_text=True text_kind=handwriting tags=['handwriting', 'notebook', 'grid'] caption='Handwritten note on lined paper with grid lines.' valid=True
- noted `04_IMG_7766.HEIC` (HEIC): category=people contains_text=False text_kind=none tags=['group', 'beach', 'trees'] caption='Group photo on sandy beach under large trees.' valid=True
- noted `05_IMG_7768.HEIC` (HEIC): category=people contains_text=False text_kind=none tags=['group', 'beach', 'trees'] caption='Group photo on sandy beach under large trees.' valid=True

### qwen3vl-4b @ 640px

| category | n |
|---|---|
| screenshots | 20 |
| people | 17 |
| documents | 11 |
| nature | 3 |
| memes | 2 |
| family | 2 |
| pets | 1 |
| travel | 1 |
| vehicles | 1 |
| events | 1 |
| food | 1 |

Per label group: documents_papers: {'documents': 4}; heic: {'people': 2}; camera_photo: {'screenshots': 4, 'pets': 1, 'nature': 1, 'documents': 1, 'travel': 1}; screenshots: {'screenshots': 6}; android_media: {'people': 3, 'memes': 1, 'vehicles': 1, 'screenshots': 1}; pictures_download: {'people': 4}; twitter: {'memes': 1, 'people': 1}; line: {'events': 1, 'screenshots': 1}; sdcard: {'people': 4}; memes_social: {'screenshots': 1, 'people': 1, 'food': 1, 'family': 1}; people_food_travel: {'documents': 1, 'screenshots': 1, 'people': 1, 'nature': 1}; screenshots_text: {'screenshots': 4}; instagram: {'people': 1, 'documents': 1}; telegram: {'screenshots': 2}; sdcard_camera: {'nature': 1, 'family': 1}; photoscans: {'documents': 2}; photoscans_ja: {'documents': 2}

- noted `00_KTP Farhan 1.jpg` (ID card (KTP), Indonesian): category=documents contains_text=True text_kind=id tags=['id', 'ktp', 'indonesia'] caption='Indonesian ID card with photo and personal details' valid=True
- noted `01_もし1000万円当ったら.jpg` (Japanese document photo): category=documents contains_text=True text_kind=handwriting tags=['handwriting', 'journal', 'text'] caption='Handwritten Japanese text on lined paper' valid=True
- noted `02_1623164944584-00c00333-7500-4adb-abd2-c92ffd77020a_.jpg` (PhotoScan scan/photo of paper): category=documents contains_text=True text_kind=handwriting tags=['handwriting', 'text', 'notes'] caption='Handwritten notes on paper with text in Indonesian.' valid=True
- noted `03_1646061944883-2fe3f742-bc85-4df1-a12a-fb2daebc3236.jpg` (PhotoScan scan/photo of paper): category=documents contains_text=True text_kind=handwriting tags=['handwriting', 'journal', 'notebook'] caption='Handwritten Japanese text on lined paper' valid=True
- noted `04_IMG_7766.HEIC` (HEIC): category=people contains_text=False text_kind=none tags=['group', 'beach', 'trees'] caption='Group photo on sandy beach under large trees.' valid=True
- noted `05_IMG_7768.HEIC` (HEIC): category=people contains_text=False text_kind=none tags=['group', 'beach', 'trees'] caption='Group photo on sandy beach under green trees.' valid=True

### qwen3vl-4b @ 768px

| category | n |
|---|---|
| screenshots | 20 |
| people | 17 |
| documents | 12 |
| nature | 3 |
| family | 2 |
| pets | 1 |
| travel | 1 |
| vehicles | 1 |
| memes | 1 |
| events | 1 |
| food | 1 |

Per label group: documents_papers: {'documents': 4}; heic: {'people': 2}; camera_photo: {'screenshots': 4, 'pets': 1, 'nature': 1, 'documents': 1, 'travel': 1}; screenshots: {'screenshots': 6}; android_media: {'people': 3, 'documents': 1, 'vehicles': 1, 'screenshots': 1}; pictures_download: {'people': 4}; twitter: {'memes': 1, 'people': 1}; line: {'events': 1, 'screenshots': 1}; sdcard: {'people': 4}; memes_social: {'screenshots': 1, 'people': 1, 'food': 1, 'family': 1}; people_food_travel: {'documents': 1, 'screenshots': 1, 'people': 1, 'nature': 1}; screenshots_text: {'screenshots': 4}; instagram: {'people': 1, 'documents': 1}; telegram: {'screenshots': 2}; sdcard_camera: {'nature': 1, 'family': 1}; photoscans: {'documents': 2}; photoscans_ja: {'documents': 2}

- noted `00_KTP Farhan 1.jpg` (ID card (KTP), Indonesian): category=documents contains_text=True text_kind=id tags=['id', 'ktp', 'indonesia'] caption='Indonesian ID card with photo and personal details' valid=True
- noted `01_もし1000万円当ったら.jpg` (Japanese document photo): category=documents contains_text=True text_kind=handwriting tags=['handwriting', 'journal', 'reflection'] caption='Handwritten Japanese text on lined paper.' valid=True
- noted `02_1623164944584-00c00333-7500-4adb-abd2-c92ffd77020a_.jpg` (PhotoScan scan/photo of paper): category=documents contains_text=True text_kind=handwriting tags=['handwriting', 'notes', 'study'] caption='Handwritten notes on feminism and history' valid=True
- noted `03_1646061944883-2fe3f742-bc85-4df1-a12a-fb2daebc3236.jpg` (PhotoScan scan/photo of paper): category=documents contains_text=True text_kind=handwriting tags=['handwriting', 'japanese', 'notebook'] caption='Japanese handwritten note on lined paper' valid=True
- noted `04_IMG_7766.HEIC` (HEIC): category=people contains_text=False text_kind=none tags=['group', 'beach', 'trees'] caption='Group photo on sandy beach under large trees.' valid=True
- noted `05_IMG_7768.HEIC` (HEIC): category=people contains_text=False text_kind=none tags=['group', 'beach', 'trees'] caption='Group photo on sandy beach under large trees.' valid=True
