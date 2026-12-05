// One outline icon set: 16px, 1.5px stroke, currentColor. Used in the
// sidebar and as single affordances (chevron), never in tinted boxes.

function Icon({ children, size = 16 }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      {children}
    </svg>
  );
}

export const IconClass = () => (
  <Icon>
    <rect x="5.5" y="1.75" width="5" height="8" rx="2.5" />
    <path d="M3 7.5a5 5 0 0 0 10 0M8 12.5v1.75M5.5 14.25h5" />
  </Icon>
);

export const IconMeet = () => (
  <Icon>
    <rect x="1.75" y="4" width="9" height="8" rx="1.5" />
    <path d="M10.75 7l3.5-2v6l-3.5-2" />
  </Icon>
);

export const IconSchedule = () => (
  <Icon>
    <rect x="1.75" y="2.75" width="12.5" height="11.5" rx="1.5" />
    <path d="M1.75 6.25h12.5M5 1.5v2.5M11 1.5v2.5" />
  </Icon>
);

export const IconUnits = () => (
  <Icon>
    <path d="M2.25 3.25c2-.75 4-.75 5.75.5 1.75-1.25 3.75-1.25 5.75-.5v10c-2-.75-4-.75-5.75.5-1.75-1.25-3.75-1.25-5.75-.5z" />
    <path d="M8 3.75v10" />
  </Icon>
);

export const IconChevron = () => (
  <Icon size={14}>
    <path d="M4 6l4 4 4-4" />
  </Icon>
);
