// LLVM's memory and scalar passes over a lift, whose accesses are calls.
#include "llvm/Analysis/CycleAnalysis.h"
#include "llvm/IR/IRBuilder.h"
#include "llvm/IR/InstIterator.h"
#include "llvm/IR/MDBuilder.h"
#include "llvm/IR/Operator.h"
#include "llvm/IR/Verifier.h"
#include "llvm/IRReader/IRReader.h"
#include "llvm/Passes/PassBuilder.h"
#include "llvm/Passes/StandardInstrumentations.h"
#include "llvm/Support/CommandLine.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/SourceMgr.h"
#include "llvm/Transforms/Utils/Local.h"
#include <optional>

using namespace llvm;
namespace {
constexpr StringRef Load = "__ld.", Store = "__st.", Device = ".d",
                    Fixed = ".s";

// What a call does to memory. One that may reach a device may trap, so it is
// not said to return.
void declare(Function &F, const json::Array &Pure) {
  auto Name = F.getName();
  auto Effects = MemoryEffects::inaccessibleMemOnly();
  if (llvm::is_contained(Pure, json::Value(Name))) {
    Effects = MemoryEffects::none();
    F.addFnAttr(Attribute::WillReturn);
  } else if (!Name.ends_with(Device))
    return;
  else if (Name.starts_with(Load))
    Effects |= MemoryEffects::readOnly();
  else if (Name.starts_with(Store))
    Effects |= MemoryEffects::writeOnly();
  F.setDoesNotThrow();
  F.setMemoryEffects(Effects);
}

// Make each call that reaches memory alone a load or store of its global.
void expose(Module &M, const json::Array &Pure) {
  auto &C = M.getContext();
  auto *Byte = Type::getInt8Ty(C);
  MDBuilder MD(C);
  for (auto &F : make_early_inc_range(M)) {
    if (!F.isDeclaration())
      continue;
    declare(F, Pure);
    auto Name = F.getName();
    bool Reads = Name.consume_front(Load);
    if (!Reads && !Name.consume_front(Store))
      continue;
    if (Name.ends_with(Device) ||
        (Reads ? F.getReturnType() : F.getArg(0)->getType()) != Byte)
      continue;
    auto *G =
        M.getOrInsertGlobal(Name.split('.').first, ArrayType::get(Byte, 0));
    for (auto *U : make_early_inc_range(F.users())) {
      auto *Call = cast<CallInst>(U);
      IRBuilder<> B(Call);
      auto *P = B.CreateGEP(Byte, G, Call->getArgOperand(Reads ? 0 : 1));
      if (!Reads)
        B.CreateAlignedStore(Call->getArgOperand(0), P, Align(1));
      else {
        auto *L = B.CreateAlignedLoad(Byte, P, Align(1));
        if (auto R = F.getAttributes().getRetAttr(Attribute::Range);
            R.isValid())
          L->setMetadata(
              LLVMContext::MD_range,
              MD.createRange(R.getRange().getLower(), R.getRange().getUpper()));
        if (Name.ends_with(Fixed))
          L->setMetadata(LLVMContext::MD_invariant_load, MDNode::get(C, {}));
        L->takeName(Call);
        Call->replaceAllUsesWith(L);
      }
      Call->eraseFromParent();
    }
  }
}

// The lifted global and byte index that pointer P is made of.
std::pair<GlobalVariable *, Value *> place(Value *P) {
  Value *At = ConstantInt::get(Type::getInt64Ty(P->getContext()), 0);
  if (auto *E = dyn_cast<GEPOperator>(P);
      E && E->getNumIndices() == 1 && E->getSourceElementType()->isIntegerTy(8))
    P = E->getPointerOperand(), At = E->getOperand(1);
  return {dyn_cast<GlobalVariable>(P), At};
}

// Undo expose. A load of no address is poison.
void hide(Module &M) {
  auto &C = M.getContext();
  auto *Byte = Type::getInt8Ty(C), *Index = Type::getInt64Ty(C);
  for (auto &F : M)
    for (auto &I : make_early_inc_range(instructions(F))) {
      auto *P = getLoadStorePointerOperand(&I);
      if (!P || getLoadStoreType(&I) != Byte)
        continue;
      IRBuilder<> B(&I);
      Value *New;
      if (auto [G, At] = place(P); G && isa<LoadInst>(I)) {
        std::string Name = (Load + G->getName()).str();
        AttributeList Attrs;
        if (auto *MD = I.getMetadata(LLVMContext::MD_range)) {
          auto R = getConstantRangeFromMetadata(*MD);
          Name += formatv(".r{0}_{1}", R.getLower().getZExtValue(),
                          (R.getUpper() - 1).getZExtValue());
          Attrs =
              Attrs.addRetAttribute(C, Attribute::get(C, Attribute::Range, R));
        }
        New = B.CreateCall(M.getOrInsertFunction(Name, Attrs, Byte, Index), At);
      } else if (G) {
        auto Name = (Store + G->getName()).str();
        New = B.CreateCall(
            M.getOrInsertFunction(Name, B.getVoidTy(), Byte, Index),
            {cast<StoreInst>(I).getValueOperand(), At});
      } else if (isa<LoadInst>(I) && isa<UndefValue>(P))
        New = B.Insert(
            BinaryOperator::CreateAdd(PoisonValue::get(Byte), B.getInt8(0)));
      else
        continue;
      if (isa<LoadInst>(I)) {
        New->takeName(&I);
        I.replaceAllUsesWith(New);
      }
      I.eraseFromParent();
      RecursivelyDeleteTriviallyDeadInstructions(P);
    }
  for (StringRef Name : {"io_read", "io_write"})
    if (auto *F = M.getFunction((Name + Device).str()); F && !F->use_empty())
      F->replaceAllUsesWith(
          M.getOrInsertFunction(Name, F->getFunctionType()).getCallee());
}

bool twoHeaded(const Cycle &C) {
  return C.getEntries().size() <= 2 &&
         llvm::all_of(C.children(), [](auto *X) { return twoHeaded(*X); });
}

bool entwined(const Cycle &C) {
  return !C.isReducible() ||
         llvm::any_of(C.children(), [](auto *X) { return entwined(*X); });
}

// Whether F has cycles entered at two blocks and none at more. A multiway hub
// forwards every entry's phis through a chain of guards, filling inactive
// columns with poison, so those keep their direct edges.
bool headless(CycleInfo &Cycles) {
  auto Top = Cycles.toplevel_cycles();
  return llvm::any_of(Top, [](auto *C) { return entwined(*C); }) &&
         llvm::all_of(Top, [](auto *C) { return twoHeaded(*C); });
}
} // namespace

int main(int argc, char **argv) {
  if (argc > 1)
    cl::ParseCommandLineOptions(argc, argv);
  ExitOnError Check("di-state: ");
  auto Input = Check(errorOrToExpected(MemoryBuffer::getSTDIN()));
  auto [Header, IR] = Input->getBuffer().split('\n');
  auto Request = Check(json::parse(Header));
  auto *Fields = Request.getAsObject();
  auto *Pure = Fields ? Fields->getArray("pure") : nullptr;
  if (!Pure || !Fields->getString("memory")) {
    errs() << "di-state: expected the pure functions and memory passes\n";
    return 1;
  }
  LLVMContext Context;
  SMDiagnostic Error;
  auto M = parseIR(MemoryBufferRef(IR, "state"), Error, Context);
  if (!M) {
    Error.print("di-state", errs());
    return 1;
  }
  LoopAnalysisManager LAM;
  FunctionAnalysisManager FAM;
  CGSCCAnalysisManager CGAM;
  ModuleAnalysisManager MAM;
  PassInstrumentationCallbacks Callbacks;
  std::optional<StandardInstrumentations> Trace;
  if (argc > 1)
    Trace.emplace(Context, false).registerCallbacks(Callbacks, &MAM);
  PassBuilder PB(nullptr, PipelineTuningOptions(), std::nullopt,
                 Trace ? &Callbacks : nullptr);
  PB.registerModuleAnalyses(MAM);
  PB.registerCGSCCAnalyses(CGAM);
  PB.registerFunctionAnalyses(FAM);
  PB.registerLoopAnalyses(LAM);
  PB.crossRegisterProxies(LAM, FAM, CGAM, MAM);
  auto Passes = [&](StringRef Stage) {
    FunctionPassManager PM;
    if (auto Pipeline = Fields->getString(Stage))
      Check(PB.parsePassPipeline(PM, *Pipeline));
    return PM;
  };
  auto Memory = Passes("memory"), Scalar = Passes("scalar"),
       Heads = Passes("heads");
  auto Run = [&](FunctionPassManager &PM, Function &F) {
    FAM.invalidate(F, PM.run(F, FAM));
  };

  expose(*M, *Pure);
  for (auto &F : *M) {
    if (F.isDeclaration())
      continue;
    auto Accesses = [&] {
      return llvm::count_if(instructions(F), [](Instruction &I) {
        return isa<LoadInst, StoreInst>(I);
      });
    };
    // A removed access can expose forwarding or a dead store earlier in the
    // function.
    auto Before = Accesses();
    while (true) {
      Run(Memory, F);
      auto After = Accesses();
      if (!After || After >= Before)
        break;
      Before = After;
    }
  }
  FAM.clear();
  hide(*M);
  for (auto &F : *M) {
    if (F.isDeclaration())
      continue;
    Run(Scalar, F);
    if (!Heads.isEmpty() && headless(FAM.getResult<CycleAnalysis>(F)))
      Run(Heads, F);
  }
  if (Trace)
    Trace->getTimePasses().print();
  if (verifyModule(*M, &errs()))
    return 1;
  M->print(outs(), nullptr);
}
