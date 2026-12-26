// 用 macOS 自带的 Vision 文字识别读图片，输出每行一个 JSON：{"t": 文字, "x": 左, "y": 上, "h": 高}（0~1 的相对坐标，y 从上往下）
// 用法：osascript -l JavaScript ocr_macos.js <图片路径>
ObjC.import('Vision');
ObjC.import('Foundation');

function run(argv) {
  const url = $.NSURL.fileURLWithPath(argv[0]);
  const req = $.VNRecognizeTextRequest.alloc.init;
  req.recognitionLevel = 0;
  req.usesLanguageCorrection = true;
  req.recognitionLanguages = $(['zh-Hans', 'en-US']);
  const handler = $.VNImageRequestHandler.alloc.initWithURLOptions(url, $({}));
  if (!handler.performRequestsError($([req]), null)) {
    return 'ERROR 无法识别这张图片';
  }
  const out = [];
  const results = req.results;
  for (let i = 0; i < results.count; i++) {
    const obs = results.objectAtIndex(i);
    const best = obs.topCandidates(1).objectAtIndex(0);
    const box = obs.boundingBox;
    out.push(JSON.stringify({t: best.string.js, x: box.origin.x, y: 1 - box.origin.y - box.size.height, h: box.size.height}));
  }
  return out.join('\n');
}
