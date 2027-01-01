import { cva, type VariantProps } from "class-variance-authority";
import type { ComponentProps } from "react";
import { cn } from "../lib/cn.ts";

export const buttonClass = cva(
  "inline-flex shrink-0 items-center justify-center gap-1.5 whitespace-nowrap rounded-md font-medium " +
    "transition-colors duration-150 select-none cursor-pointer disabled:pointer-events-none disabled:opacity-45 " +
    "[&_svg]:size-4 [&_svg]:shrink-0",
  {
    variants: {
      variant: {
        primary: "bg-inverse text-inverse-fg hover:bg-inverse/85",
        secondary: "border border-line-strong bg-raised text-fg shadow-xs hover:bg-hover",
        ghost: "text-fg-muted hover:bg-hover hover:text-fg",
        record: "bg-rec text-white hover:bg-rec/90",
        danger: "text-danger hover:bg-danger/10",
        dangerSolid: "bg-danger text-white hover:bg-danger/90",
        link: "h-auto px-0 text-brand underline-offset-4 hover:underline max-sm:min-h-11",
      },
      size: {
        sm: "h-7 px-2.5 text-(length:--rm-size-label) max-sm:h-11 max-sm:px-3 max-sm:text-(length:--rm-size-control)",
        md: "h-8 px-3 text-(length:--rm-size-control) max-sm:h-11",
        lg: "h-10 px-4 text-(length:--rm-size-body) max-sm:h-11",
        icon: "size-8 max-sm:size-11",
        iconSm: "size-7 max-sm:size-11 [&_svg]:size-3.5",
      },
    },
    defaultVariants: { variant: "secondary", size: "md" },
  },
);

type ButtonProps = ComponentProps<"button"> & VariantProps<typeof buttonClass>;

export function Button({ className, variant, size, type = "button", ...props }: ButtonProps) {
  return <button type={type} className={cn(buttonClass({ variant, size }), className)} {...props} />;
}
