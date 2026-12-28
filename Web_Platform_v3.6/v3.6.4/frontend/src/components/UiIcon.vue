<template>
  <el-icon class="ui-icon" aria-hidden="true">
    <component :is="iconComp" />
  </el-icon>
</template>

<script setup>
import { computed } from 'vue'
import {
  Odometer,
  CirclePlus,
  RefreshRight,
  Document,
  Download,
  Operation,
  Switch,
  Histogram,
  Cpu,
  Cloudy,
  Clock,
  Monitor,
  FolderOpened,
  Refresh,
  ArrowRight,
  Menu as IconMenu,
  Close,
  DataAnalysis,
  PieChart,
  Finished,
  Coin,
  TrendCharts,
  Timer,
  Reading, Connection, SetUp, FolderAdd, Right, CircleCheckFilled, DocumentChecked, Plus,
} from '@element-plus/icons-vue'

const props = defineProps({ name: { type: String, required: true } })
const iconMap = {
  guide: Reading,
  connect: Connection,
  setup: SetUp,
  addfolder: FolderAdd,
  right: Right,
  checked: CircleCheckFilled,
  report: DocumentChecked,
  plus: Plus,
  dashboard: Odometer,
  new: CirclePlus,
  revision: RefreshRight,
  experiments: Document,
  tune: Operation,
  compare: Switch,
  aggregate: Histogram,
  models: Cpu,
  cloud: Cloudy,
  history: Clock,
  jobs: Monitor,
  download: Download,
  folder: FolderOpened,
  refresh: Refresh,
  arrow: ArrowRight,
  menu: IconMenu,
  close: Close,
  experiment: DataAnalysis,
  coverage: PieChart,
  checklist: Finished,
  tokens: Coin,
  pulse: TrendCharts,
  clock: Timer,
}
const iconComp = computed(() => iconMap[props.name] || Document)
</script>
