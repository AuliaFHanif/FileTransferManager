import sys, json
sys.path.insert(0, r"C:\Users\fhani\Documents\Code\SynologyInterface\spikes")
import t0_vlm_bench as tb
tests = [
    '```json\n{"category":"Document","tags":["#KTP","ID Card","a very long tag four","id card"],"caption":"An Indonesian ID card on a table.","contains_text":true,"text_kind":"id","confidence":0.92}\n```',
    'Here is the JSON:\n{"category":"food","tags":["noodles"],"caption":"x","contains_text":"false","text_kind":"none","confidence":1.5}\nThanks!',
    '{"category":"People & Selfies","tags":["selfie"],"caption":"A selfie.","contains_text":false,"text_kind":"","confidence":"high"}',
    '{"category":"weird_unknown_cat","tags":"cat, dog, pet","caption":"Cats.","contains_text":false,"text_kind":"none","confidence":0.5}',
    'no json here',
    '',
]
for t in tests:
    try:
        print("OK ", json.dumps(tb.parse_analysis(t), ensure_ascii=False))
    except tb.AnalysisError as e:
        print("ERR", e.code, e.detail[:60])
