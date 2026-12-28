<template>
  <svg class="practice-art" viewBox="0 0 170 150" fill="none" aria-hidden="true">
    <defs>
      <linearGradient :id="'ink'+step" x2=".65" y2="1"><stop :stop-color="light"/><stop offset="1" :stop-color="dark"/></linearGradient>
      <linearGradient :id="'glass'+step" x2=".45" y2="1">
        <stop stop-color="white"/><stop offset="1" :stop-color="tint"/>
      </linearGradient>
    </defs>
    <g :stroke="light" stroke-width="1" opacity=".38">
      <path d="M0 106 103 55l67 33M22 139l148-74M81 150l89-45M0 64l163 81M18 43l152 76M98 45l72 36" />
    </g>
    <path d="M19 109 87 76l69 33-67 34Z" :fill="dark" opacity=".13"/>
    <path d="M19 99v7q0 4 4 6l62 30q4 2 8 0l60-30q4-2 4-6v-7" :fill="light" opacity=".56"/>
    <path d="M22 96 84 66q4-2 8 0l62 30q6 3 0 7l-61 30q-4 2-8 0l-63-30q-6-4 0-7" :fill="glass" stroke="white" stroke-width="2"/>
    <g v-if="step===1">
      <g transform="matrix(1 .32 0 1 41 17)">
        <rect x="7" y="-6" width="84" height="75" rx="9" :fill="light"/>
        <rect width="86" height="74" rx="9" :fill="ink" stroke="white" stroke-width="1.5"/>
        <path d="M1 18H85" stroke="white" opacity=".55"/>
        <circle v-for="x in [10,17,24]" :key="x" :cx="x" cy="10" r="2" fill="white"/>
        <path d="m29 34-11 10 11 10m25-20 11 10-11 10M46 30l-9 29" stroke="white" stroke-width="4.6" stroke-linecap="round" stroke-linejoin="round"/>
      </g>
      <circle cx="123" cy="101" r="20" fill="#22b99d" stroke="white" stroke-width="4"/>
      <path d="m114 101 6 6 12-13" stroke="white" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>
    </g>
    <g v-else-if="step===2">
      <g transform="matrix(1 .22 0 1 78 67)">
        <ellipse cx="-9" cy="6" rx="43" ry="50" :fill="dark"/>
        <ellipse rx="43" ry="50" :fill="ink" stroke="white" stroke-width="2"/>
        <ellipse rx="32" ry="38" fill="white"/>
        <ellipse rx="24" ry="29" :fill="ink"/>
        <ellipse rx="15" ry="18" fill="white"/>
        <ellipse rx="7" ry="9" :fill="dark"/>
      </g>
      <path d="m79 67 56-38" stroke="#114c65" stroke-width="6" stroke-linecap="round"/>
      <path d="m79 65 56-38" stroke="#fff" stroke-width="2.5" stroke-linecap="round"/>
      <path d="m113 39 7-17 22-13-5 17 15 3-24 15z" fill="#ffae49"/>
      <path d="m113 39 24-13 15 3-24 15z" fill="#f17b32"/>
    </g>
    <g v-else>
      <g v-for="(h,i) in [37,64,90]" :key="h" :transform="'translate('+(35+i*32)+' '+(93+i*3-h)+')'">
        <path :d="'M0 0l14-7 15 7v'+h+'l-15 8L0 '+h+'Z'" :fill="ink"/>
        <path :d="'M14 8l15-8v'+h+'l-15 8Z'" :fill="dark" opacity=".65"/>
        <path d="m0 0 14-7 15 7-15 8z" :fill="light" stroke="white"/>
      </g>
      <g transform="matrix(1 .28 0 1 73 68)">
        <rect width="65" height="42" rx="8" :fill="glass" stroke="white" stroke-width="2"/>
        <path d="M11 13h43M11 29h43" :stroke="dark" stroke-width="3" stroke-linecap="round"/>
        <circle cx="22" cy="13" r="6" :fill="dark" stroke="white" stroke-width="2"/>
        <circle cx="43" cy="29" r="6" :fill="dark" stroke="white" stroke-width="2"/>
      </g>
    </g>
    <path d="M18 31v12m-6-6h12m119 28v9m-4.5-4.5h9" :stroke="light" stroke-width="2.6" stroke-linecap="round"/>
  </svg>
</template>
<script setup>
const props = defineProps({ step: { type: Number, required: true } })
const [light, dark, tint] = [
  ['#86b9ff','#2454e6','#c1d9ff'],
  ['#62dcca','#008b80','#b0f2e7'],
  ['#b9a5ff','#673ae2','#d7c8ff'],
][props.step - 1]
const ink = 'url(#ink'+props.step+')'
const glass = 'url(#glass'+props.step+')'
</script>
