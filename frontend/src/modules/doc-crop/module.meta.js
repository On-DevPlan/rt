import { defineModule, definePage } from '../../framework/schema.js'

export default defineModule({
  id: 'doc-crop',
  title: 'Doc Crop',
  description: '上传身份证或文档照片，自动检测纸张/卡证四边、透视拉正、增强扫描效果，导出主体裁剪图。无状态：图片只在内存中处理，不落盘不存储。',
  order: 45,
  color: '#3f6fb5',
  pages: [
    definePage({
      id: 'doc-crop-studio',
      title: '证件/文档主体裁剪 · 透视拉正',
      route: '/doc-crop/studio',
      entry: './pages/DocCropPage.jsx',
      summary: '上传身份证或文档照片 → DocAligner ONNX 检测四角 → 自动判定版式/朝向 → 透视拉正 + 增强 → 预览并下载裁剪后的主体图。',
      order: 0,
      tags: ['image', 'document', 'idcard', 'docaligner', 'onnx', 'opencv', 'perspective']
    })
  ],
  widgets: []
})