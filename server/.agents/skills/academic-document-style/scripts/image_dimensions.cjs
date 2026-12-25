"use strict";

/**
 * 轻量图片尺寸读取：仅解析 PNG/GIF/BMP/JPEG 文件头，不依赖额外 npm 包。
 * 两种文档构造器共用本模块，保证在只预装 docx/pptxgenjs 的沙箱中也能完成版式容量检查。
 */

/** 从图片缓冲区读取宽高与类型；无法识别或文件截断时返回 null，由调用方给出可操作错误。 */
function readImageDimensions(buffer) {
  if (buffer.length >= 24 && buffer.subarray(0, 8).equals(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]))) {
    return { width: buffer.readUInt32BE(16), height: buffer.readUInt32BE(20), type: "png" };
  }
  if (buffer.length >= 10 && buffer.subarray(0, 3).toString("ascii") === "GIF") {
    return { width: buffer.readUInt16LE(6), height: buffer.readUInt16LE(8), type: "gif" };
  }
  if (buffer.length >= 26 && buffer.subarray(0, 2).toString("ascii") === "BM") {
    return { width: Math.abs(buffer.readInt32LE(18)), height: Math.abs(buffer.readInt32LE(22)), type: "bmp" };
  }
  if (buffer.length >= 4 && buffer[0] === 0xff && buffer[1] === 0xd8) {
    let offset = 2;
    while (offset + 4 <= buffer.length) {
      if (buffer[offset] !== 0xff) {
        offset += 1;
        continue;
      }
      let marker = buffer[offset + 1];
      offset += 2;
      while (marker === 0xff && offset < buffer.length) {
        marker = buffer[offset];
        offset += 1;
      }
      if (marker === 0xd8 || marker === 0x01 || (marker >= 0xd0 && marker <= 0xd7)) {
        continue;
      }
      // 截断文件可能在段长度字段前结束，必须先确认剩余字节数再读取，保持失败返回 null 的契约。
      if (offset + 2 > buffer.length) {
        break;
      }
      const length = buffer.readUInt16BE(offset);
      const isSof = marker >= 0xc0 && marker <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(marker);
      if (isSof && offset + 8 <= buffer.length) {
        return {
          width: buffer.readUInt16BE(offset + 5),
          height: buffer.readUInt16BE(offset + 3),
          type: "jpg",
        };
      }
      if (length < 2) {
        break;
      }
      offset += length;
    }
  }
  return null;
}

module.exports = { readImageDimensions };
